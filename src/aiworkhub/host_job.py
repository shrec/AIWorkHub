"""Host jobs (NF-2026-02500): ordered shell-free argv steps on a pinned commit.

A job is an ordered list of named steps that runs, detached, in a hub-owned
scratch tree checked out at ONE pinned commit (default ``HEAD``, resolved to a
full object id when the job starts, so a canonical HEAD that moves during the
job never changes what it runs on). The tree is a ``git worktree add
--detach`` under the repository's ignored runtime area
(``.aiworkhub/runtime/worktrees/hostjob_<job_id>/worktree``), the exact layout
``worker_workspace.cleanup_workspace`` owns, and never the canonical tree.

Step kinds:

* ``run`` -- one argv list, validated by the validation-command parser
  (``worker_workspace.validation_argv``) and spawned with ``shell=False``;
* ``decide`` -- read a JSON file an earlier step wrote, follow a JSON path and
  map the scalar found there to the next step name (or ``$end``); an unreadable
  file, a missing path or an unmapped value fails the job, never passes it;
* ``promote`` -- copy declared output paths from the job tree back to the
  canonical tree, only inside the job's declared ``promote_allowed`` patterns.

A job-level ``on_fail`` names a ``run`` step executed when any step fails.

Execution reuses what already exists rather than inventing a second policy:
the detached child is spawned the way ``recipe_runner.start_detached_run``
spawns its child, the steps run while the job holds the hub's ``cpu_heavy``
lease (``hub_resource_queue.held`` -- the lease host validation holds, with
its wait bound), the status file is written with ``recipe_runner``'s atomic
writer, and a finished job emits one manager callback through
``callback_store.enqueue_callback`` when the starter bound one. The durable
record (``record.json``) and the ONE receipt (``receipt.json``) live under
``.aiworkhub/runtime/host_jobs/<job_id>/`` and survive cancel and resume.
"""

from __future__ import annotations

import fnmatch
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from typing import Any, Iterable, Mapping, Sequence

from . import hub_resource_queue, platform_io, recipe_runner
from ._platform_process import _valid_pid

SCHEMA_ID = "aiworkhub.host_job.v1"
RECEIPT_SCHEMA_ID = "aiworkhub.host_job_receipt.v1"
HOST_JOBS_REL = (".aiworkhub", "runtime", "host_jobs")
# ``worker_workspace.cleanup_workspace`` accepts an in-repository tree only
# under this canonical runtime root, so the job tree lives exactly there.
WORKTREES_REL = (".aiworkhub", "runtime", "worktrees")
# Kept short: Windows CreateProcess refuses a step cwd past MAX_PATH, and the
# tree path is nested under the repository's own runtime area. A prefix clash
# with an existing tree is refused (host_job_tree_exists), never reused.
TREE_PREFIX = "hj_"
TREE_ID_CHARS = 12
RECORD_FILE = "record.json"
RECEIPT_FILE = "receipt.json"
LAUNCHER_FILE = "launcher.json"
CHILD_LOG_FILE = "child.log"
LOG_DIR = "logs"

KIND_RUN = "run"
KIND_DECIDE = "decide"
KIND_PROMOTE = "promote"
STEP_KINDS: frozenset[str] = frozenset({KIND_RUN, KIND_DECIDE, KIND_PROMOTE})
END = "$end"

STATE_QUEUED = "queued"
STATE_WAITING_RESOURCE = "waiting_resource"
STATE_RUNNING = "running"
STATE_COMPLETED = "completed"
STATE_FAILED = "failed"
STATE_CANCELLED = "cancelled"
STATE_LOST = "lost"
TERMINAL_STATES: frozenset[str] = frozenset(
    {STATE_COMPLETED, STATE_FAILED, STATE_CANCELLED, STATE_LOST}
)
# Callback transition per terminal state: the outbox only carries the
# canonical terminal callback classes (task_fsm.TERMINAL_CALLBACK_CLASSES).
CALLBACK_TRANSITIONS: Mapping[str, str] = {
    STATE_COMPLETED: "review_ready",
    STATE_FAILED: "validation_failed",
    STATE_CANCELLED: "blocked",
    STATE_LOST: "blocked",
}

MAX_STEPS = 64
MAX_TRANSITIONS = 256
MAX_ARGV_ITEMS = 256
MAX_ARG_CHARS = 8192
MAX_PATHS = 200
MAX_ROWS = 400
MAX_CHANGED_FILES = 500
MAX_DECIDE_FILE_BYTES = 1024 * 1024
# The bounded per-row log excerpt: the same cap a recipe digest uses per stream.
LOG_EXCERPT_BYTES = recipe_runner.MAX_TAIL_CHARS
_STEP_NAME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_.-]{0,63}$")
_JOB_ID_RE = re.compile(r"^[0-9a-f]{32}$")
_OID_RE = re.compile(r"^(?:[0-9a-f]{40}|[0-9a-f]{64})$")


class HostJobError(ValueError):
    """A refused job operation; ``str(exc)`` is a stable ``cause:detail`` code."""

    @property
    def reason(self) -> str:
        return str(self).split(":", 1)[0]


def _utcnow_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


# --- paths -------------------------------------------------------------------


def _job_id(job_id: object) -> str:
    if not isinstance(job_id, str) or not _JOB_ID_RE.fullmatch(job_id):
        raise HostJobError("host_job_id_invalid")
    return job_id


def job_dir(repo_root: str | os.PathLike[str], job_id: str) -> Path:
    return Path(repo_root).joinpath(*HOST_JOBS_REL, _job_id(job_id))


def record_path(repo_root: str | os.PathLike[str], job_id: str) -> Path:
    return job_dir(repo_root, job_id) / RECORD_FILE


def receipt_path(repo_root: str | os.PathLike[str], job_id: str) -> Path:
    return job_dir(repo_root, job_id) / RECEIPT_FILE


def _tree_paths(root: Path, job_id: str) -> tuple[Path, Path]:
    base = root.joinpath(*WORKTREES_REL, TREE_PREFIX + _job_id(job_id)[:TREE_ID_CHARS])
    return base / "worktree", base / "home"


def _relative(value: object, label: str) -> str:
    """A non-empty, relative, traversal-free POSIX path (refused otherwise)."""
    if not isinstance(value, str) or not value.strip() or "\x00" in value or "\\" in value:
        raise HostJobError(f"host_job_{label}_invalid:{str(value)[:120]}")
    pure = PurePosixPath(value)
    if pure.is_absolute() or ".." in pure.parts or re.match(r"^[A-Za-z]:", value):
        raise HostJobError(f"host_job_{label}_outside_tree:{value[:120]}")
    text = pure.as_posix()
    if text in ("", "."):
        raise HostJobError(f"host_job_{label}_invalid:{value[:120]}")
    return text


def _beneath(base: Path, relative: str) -> Path:
    target = (base / relative).resolve()
    if target != base.resolve() and base.resolve() not in target.parents:
        raise HostJobError(f"host_job_path_escapes_tree:{relative[:120]}")
    return target


def _step_argv0(argv0: str, cwd: Path, tree: Path) -> str:
    """A relative executable path made absolute against the step cwd, inside the tree.

    Windows CreateProcess resolves a relative executable against the PARENT's
    cwd, not Popen's ``cwd=``, so a job could run the canonical repository's
    binary instead of its pinned tree's copy. A bare program name (no
    separator) and an absolute path keep their meaning (PATH lookup / as given).
    """
    if ("/" not in argv0 and "\\" not in argv0) or Path(argv0).is_absolute():
        return argv0
    try:
        return str(_beneath(tree, str(cwd / argv0)))
    except HostJobError as exc:
        raise HostJobError(f"host_job_argv0_outside_tree:{argv0[:120]}") from exc


# --- spec validation ----------------------------------------------------------


def validate_argv(argv: object, *, step: str = "") -> list[str]:
    """The step's argv, refused unless the validation-command parser returns it unchanged.

    ``worker_workspace.validation_argv`` is the one shell-free command parser
    (no pipes, redirections, separators, newlines or backticks); the argv is
    joined with POSIX quoting and must lex back to exactly itself, so an env
    assignment or ``cd`` prefix it would strip is refused rather than altered.
    """
    from . import worker_workspace

    label = step or "?"
    if isinstance(argv, (str, bytes)) or not isinstance(argv, (list, tuple)):
        raise HostJobError(f"host_job_argv_not_a_list:{label}")
    items = list(argv)
    if not items or len(items) > MAX_ARGV_ITEMS:
        raise HostJobError(f"host_job_argv_size_invalid:{label}")
    for item in items:
        if not isinstance(item, str) or "\x00" in item or len(item) > MAX_ARG_CHARS:
            raise HostJobError(f"host_job_argv_item_invalid:{label}")
    if not items[0].strip():
        raise HostJobError(f"host_job_argv_executable_blank:{label}")
    try:
        parsed = worker_workspace.validation_argv(shlex.join(items))
    except worker_workspace.WorkspaceError as exc:
        raise HostJobError(f"host_job_argv_refused:{label}:{exc}"[:300]) from exc
    if parsed != items:
        raise HostJobError(f"host_job_argv_not_shell_free:{label}")
    return items


def _json_path(raw: object, step: str) -> list[str | int]:
    if isinstance(raw, str):
        parts: list[Any] = [part for part in raw.split(".") if part != ""]
    elif isinstance(raw, (list, tuple)):
        parts = list(raw)
    else:
        raise HostJobError(f"host_job_decide_path_invalid:{step}")
    if not parts or len(parts) > 32:
        raise HostJobError(f"host_job_decide_path_invalid:{step}")
    for part in parts:
        if isinstance(part, bool) or not isinstance(part, (str, int)):
            raise HostJobError(f"host_job_decide_path_invalid:{step}")
    return parts


def parse_spec(
    steps: object,
    *,
    on_fail: object = None,
    promote_allowed: object = None,
) -> dict[str, Any]:
    """Normalise and validate one job spec; every refusal names its cause."""
    if not isinstance(steps, (list, tuple)) or not steps:
        raise HostJobError("host_job_steps_missing")
    if len(steps) > MAX_STEPS:
        raise HostJobError(f"host_job_too_many_steps:{len(steps)}>{MAX_STEPS}")
    normalised: list[dict[str, Any]] = []
    names: list[str] = []
    for raw in steps:
        if not isinstance(raw, Mapping):
            raise HostJobError("host_job_step_not_an_object")
        name = raw.get("name")
        if not isinstance(name, str) or not _STEP_NAME_RE.fullmatch(name):
            raise HostJobError(f"host_job_step_name_invalid:{str(name)[:64]}")
        if name in names:
            raise HostJobError(f"host_job_step_name_duplicate:{name}")
        names.append(name)
        kind = raw.get("kind", KIND_RUN)
        if not isinstance(kind, str) or kind not in STEP_KINDS:
            raise HostJobError(f"host_job_step_kind_unknown:{name}:{str(kind)[:32]}")
        step: dict[str, Any] = {"name": name, "kind": kind}
        if raw.get("next") is not None:
            step["next"] = raw["next"]
        if kind == KIND_RUN:
            step["argv"] = validate_argv(raw.get("argv"), step=name)
            if raw.get("cwd") not in (None, "", "."):
                step["cwd"] = _relative(raw.get("cwd"), "cwd")
        elif kind == KIND_DECIDE:
            step["file"] = _relative(raw.get("file"), "decide_file")
            step["path"] = _json_path(raw.get("path"), name)
            mapping = raw.get("map")
            if not isinstance(mapping, Mapping) or not mapping:
                raise HostJobError(f"host_job_decide_map_missing:{name}")
            step["map"] = {str(key): value for key, value in mapping.items()}
            if raw.get("default") is not None:
                step["default"] = raw["default"]
        else:
            paths = raw.get("paths")
            if not isinstance(paths, (list, tuple)) or not paths or len(paths) > MAX_PATHS:
                raise HostJobError(f"host_job_promote_paths_invalid:{name}")
            step["paths"] = [_relative(path, "promote_path") for path in paths]
        normalised.append(step)
    allowed: list[str] = []
    if promote_allowed is not None:
        if not isinstance(promote_allowed, (list, tuple)) or len(promote_allowed) > MAX_PATHS:
            raise HostJobError("host_job_promote_allowed_invalid")
        allowed = [_relative(pattern, "promote_allowed") for pattern in promote_allowed]
    if any(step["kind"] == KIND_PROMOTE for step in normalised) and not allowed:
        raise HostJobError("host_job_promote_allowed_missing")
    if on_fail is not None:
        if on_fail not in names:
            raise HostJobError(f"host_job_on_fail_unknown:{str(on_fail)[:64]}")
        if normalised[names.index(on_fail)]["kind"] != KIND_RUN:
            raise HostJobError(f"host_job_on_fail_not_a_run_step:{on_fail}")
        if len(names) == 1:
            raise HostJobError(f"host_job_on_fail_is_the_only_step:{on_fail}")
    targets = set(names) | {END}
    for step in normalised:
        refs = [step.get("next")] + list(step.get("map", {}).values()) + [step.get("default")]
        for ref in refs:
            if ref is None:
                continue
            if not isinstance(ref, str):  # an unhashable value must never reach the set lookup
                raise HostJobError(
                    f"host_job_step_invalid:{step['name']}:target_not_a_string:{type(ref).__name__}"
                )
            if ref not in targets:
                raise HostJobError(f"host_job_step_target_unknown:{step['name']}:{ref[:64]}")
    return {"steps": normalised, "on_fail": on_fail, "promote_allowed": allowed}


def _default_next(steps: Sequence[Mapping[str, Any]], index: int, on_fail: str | None) -> str:
    """The next step in declared order, skipping the on_fail step; ``$end`` after the last."""
    for later in steps[index + 1 :]:
        if later["name"] != on_fail:
            return str(later["name"])
    return END


# --- git helpers ---------------------------------------------------------------


def _git(argv: list[str], cwd: Path, *, phase: str) -> subprocess.CompletedProcess[Any]:
    from . import worker_workspace

    return worker_workspace._run(
        argv, cwd=cwd, timeout=worker_workspace.WORKTREE_CREATE_TIMEOUT_SECONDS, phase=phase
    )


def resolve_commit(repo_root: Path, commit: str) -> str:
    """The full object id of ``commit`` in the canonical repository, resolved once."""
    # Strip FIRST, then refuse: the value checked is exactly the value git sees.
    value = commit.strip() if isinstance(commit, str) else ""
    if not value or value.startswith("-"):
        raise HostJobError("host_job_commit_invalid")
    result = _git(
        ["git", "rev-parse", "--verify", "--quiet", "--end-of-options", f"{value}^{{commit}}"],
        repo_root,
        phase="host_job_resolve_commit",
    )
    oid = (result.stdout or "").strip()
    if result.returncode != 0 or not _OID_RE.fullmatch(oid):
        raise HostJobError(f"host_job_commit_unresolved:{value[:80]}")
    return oid


def _create_tree(root: Path, job_id: str, oid: str) -> Path:
    from . import worker_workspace

    path, home = _tree_paths(root, job_id)
    if path.exists() or home.exists():
        raise HostJobError(f"host_job_tree_exists:{job_id}")
    path.parent.mkdir(parents=True, exist_ok=False)
    home.mkdir()
    try:
        result = _git(
            ["git", "worktree", "add", "--detach", str(path), oid], root, phase="host_job_tree"
        )
    except BaseException:
        worker_workspace.cleanup_workspace(root, path, home)
        raise
    if result.returncode != 0:
        worker_workspace.cleanup_workspace(root, path, home)
        raise HostJobError(f"host_job_tree_create_failed:{(result.stderr or '')[-240:]}")
    return path


def discard_tree(repo_root: str | os.PathLike[str], job_id: str) -> dict[str, Any]:
    """Remove a finished job's scratch tree; the record and receipt stay."""
    from . import worker_workspace

    root = Path(repo_root).resolve()
    record = _load(root, job_id)
    if record.get("state") not in TERMINAL_STATES:
        raise HostJobError(f"host_job_not_terminal:{record.get('state')}")
    path, home = _tree_paths(root, job_id)
    residue = worker_workspace.cleanup_workspace(root, path, home)
    record["tree_discarded_at"] = _utcnow_iso()
    _write(record_path(root, job_id), record)
    return {"ok": True, "job_id": job_id, "residue": residue}


def _changed_files(tree: Path) -> list[str]:
    result = _git(
        ["git", "status", "--porcelain=v1", "-z", "--untracked-files=all"],
        tree,
        phase="host_job_changed_files",
    )
    if result.returncode != 0:
        raise HostJobError("host_job_changed_files_unreadable")
    entries = [entry for entry in (result.stdout or "").split("\x00") if entry]
    paths: list[str] = []
    skip_next = False
    for entry in entries:
        if skip_next:  # the source half of a rename record
            skip_next = False
            continue
        status, path = entry[:2], entry[3:]
        if status[0] in "RC":
            skip_next = True
        paths.append(path)
    return sorted(set(paths))[:MAX_CHANGED_FILES]


# --- record I/O ------------------------------------------------------------------


def _write(path: Path, record: Mapping[str, Any]) -> None:
    recipe_runner._write_status(path, record)


def _load(root: Path, job_id: str) -> dict[str, Any]:
    path = record_path(root, job_id)
    for _ in range(20):
        try:
            loaded = recipe_runner._load_status(path)
        except FileNotFoundError as exc:
            raise HostJobError(f"host_job_unknown:{job_id}") from exc
        if loaded is not None:
            return loaded
        time.sleep(0.05)
    raise HostJobError(f"host_job_record_unreadable:{job_id}")


def _load_path(path: Path) -> dict[str, Any]:
    loaded = recipe_runner._load_status(path)
    if loaded is None:
        raise HostJobError("host_job_record_unreadable")
    return loaded


# --- start / resume --------------------------------------------------------------


def _callback_binding(callback: object) -> dict[str, str] | None:
    if callback is None:
        return None
    if not isinstance(callback, Mapping):
        raise HostJobError("host_job_callback_invalid")
    binding = {key: str(callback.get(key) or "").strip() for key in ("task_id", "provider", "thread_id")}
    # An empty provider is dropped by enqueue_callback at finish: refuse it now, not silently later.
    if not all(binding.values()):
        raise HostJobError("host_job_callback_incomplete")
    return binding


def _spawn(root: Path, path: Path) -> int:
    """Launch the detached child exactly the way recipe_runner launches its own."""
    env = dict(os.environ)
    env["PYTHONPATH"] = str(Path(__file__).resolve().parent.parent)
    argv = [sys.executable, "-P", "-m", "aiworkhub.host_job", "--detached-job", str(path)]
    with open(path.with_name(CHILD_LOG_FILE), "ab") as log_handle:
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
    _write(path.with_name(LAUNCHER_FILE), {"pid": process.pid,
                                           "start_ticks": _start_ticks(process.pid),
                                           "spawned_at": _utcnow_iso()})
    return int(process.pid)


def start(
    repo_root: str | os.PathLike[str],
    steps: object = None,
    *,
    commit: str = "HEAD",
    on_fail: object = None,
    promote_allowed: object = None,
    callback: object = None,
    resume_job_id: str | None = None,
    resume_from: str | None = None,
    db_path: str | os.PathLike[str] | None = None,
    resource_wait_seconds: float | None = None,
    spawn: bool = True,
) -> dict[str, Any]:
    """Queue a new job (or resume one in its same tree) and return at once."""
    root = Path(repo_root)
    if not root.is_dir():
        raise HostJobError(f"host_job_repository_invalid:{root}")
    root = root.resolve()
    if resume_job_id is not None or resume_from is not None:
        return _resume(root, resume_job_id, resume_from, spawn=spawn)
    spec = parse_spec(steps, on_fail=on_fail, promote_allowed=promote_allowed)
    binding = _callback_binding(callback)
    if resource_wait_seconds is None:
        from . import host_validation_stage

        wait = float(host_validation_stage.DEFAULT_RESOURCE_WAIT_SECONDS)
    else:
        wait = float(resource_wait_seconds)
    if not wait > 0:
        raise HostJobError(f"host_job_resource_wait_invalid:{resource_wait_seconds!r}"[:80])
    database = Path(db_path) if db_path is not None else hub_resource_queue.default_db_path(root)
    oid = resolve_commit(root, commit)
    job_id = uuid.uuid4().hex
    tree = _create_tree(root, job_id, oid)
    path = record_path(root, job_id)
    record: dict[str, Any] = {
        "schema_id": SCHEMA_ID,
        "job_id": job_id,
        "repository": str(root),
        "state": STATE_QUEUED,
        "requested_commit": commit,
        "pinned_commit": oid,
        "tree": str(tree),
        "steps": spec["steps"],
        "on_fail": spec["on_fail"],
        "promote_allowed": spec["promote_allowed"],
        "start_step": next(s["name"] for s in spec["steps"] if s["name"] != spec["on_fail"]),
        "attempt": 1,
        "rows": [],
        "db_path": str(database),
        "resource_wait_seconds": wait,
        "inherited_pythonpath": os.environ.get("PYTHONPATH"),
        "queued_at": _utcnow_iso(),
        "record_path": str(path),
        "receipt_path": str(path.with_name(RECEIPT_FILE)),
    }
    if binding is not None:
        record["callback"] = binding
    _write(path, record)
    reply = {"ok": True, "schema_id": SCHEMA_ID, "job_id": job_id, "state": STATE_QUEUED,
             "pinned_commit": oid, "tree": str(tree), "record_path": str(path)}
    if spawn:
        reply["pid"] = _spawn_or_fail(root, path, record)
    return reply


def _spawn_or_fail(root: Path, path: Path, record: dict[str, Any]) -> int:
    try:
        return _spawn(root, path)
    except OSError as exc:
        record.update(
            state=STATE_FAILED,
            error=f"host_job_spawn_failed:{type(exc).__name__}:{exc}"[:240],
            finished_at=_utcnow_iso(),
        )
        _write(path, record)
        raise HostJobError(f"host_job_spawn_failed:{type(exc).__name__}") from exc


def _resume(root: Path, job_id: object, step: object, *, spawn: bool) -> dict[str, Any]:
    if not isinstance(job_id, str) or not isinstance(step, str):
        raise HostJobError("host_job_resume_needs_job_id_and_from")
    record = _load(root, _job_id(job_id))
    state = _observed_state(root, record)
    if state not in TERMINAL_STATES:
        raise HostJobError(f"host_job_still_active:{state}")
    names = [str(item["name"]) for item in record.get("steps") or []]
    if step not in names:
        raise HostJobError(f"host_job_resume_step_unknown:{step[:64]}")
    tree = Path(str(record.get("tree") or ""))
    if record.get("tree_discarded_at") or not tree.is_dir():
        raise HostJobError("host_job_tree_missing")
    # The previous attempt's terminal fields go, so this attempt reports only itself.
    for key in ("finished_at", "error", "current_step", "failed_step", "verdict", "lease", "pid",
                "pid_start_ticks", "cancelled_at", "cancelled_step", "cancelled_pids",
                "cancelled_pids_skipped", "changed_files_error"):
        record.pop(key, None)
    record.update(
        state=STATE_QUEUED,
        start_step=step,
        attempt=int(record.get("attempt") or 1) + 1,
        resumed_at=_utcnow_iso(),
    )
    path = record_path(root, job_id)
    # The previous attempt's dead launcher would make this queued record read as lost (resumable twice).
    path.with_name(LAUNCHER_FILE).unlink(missing_ok=True)
    _write(path, record)
    reply = {"ok": True, "schema_id": SCHEMA_ID, "job_id": job_id, "state": STATE_QUEUED,
             "resumed_from": step, "attempt": record["attempt"],
             "pinned_commit": record.get("pinned_commit"), "tree": str(tree),
             "record_path": str(path)}
    if spawn:
        reply["pid"] = _spawn_or_fail(root, path, record)
    return reply


# --- the step loop (runs in the detached child) ------------------------------------


def _excerpt(path: Path) -> dict[str, Any]:
    try:
        size = path.stat().st_size
        with open(path, "rb") as handle:
            head = handle.read(LOG_EXCERPT_BYTES)
            if size > LOG_EXCERPT_BYTES:
                handle.seek(size - LOG_EXCERPT_BYTES)
                tail = handle.read(LOG_EXCERPT_BYTES)
            else:
                tail = head
    except OSError:
        return {"log_bytes": 0, "log_head": "", "log_tail": "", "log_truncated": False}
    return {
        "log_bytes": size,
        "log_head": head.decode("utf-8", "replace"),
        "log_tail": tail.decode("utf-8", "replace"),
        "log_truncated": size > LOG_EXCERPT_BYTES,
    }


def _step_env(record: Mapping[str, Any]) -> dict[str, str]:
    """The child's environment minus the PYTHONPATH it was given to import the hub."""
    env = dict(os.environ)
    inherited = record.get("inherited_pythonpath")
    if isinstance(inherited, str):
        env["PYTHONPATH"] = inherited
    else:
        env.pop("PYTHONPATH", None)
    return env


def _run_step(
    step: Mapping[str, Any], tree: Path, log_path: Path, record: dict[str, Any], path: Path
) -> dict[str, Any]:
    cwd = _beneath(tree, str(step.get("cwd") or ".")) if step.get("cwd") else tree
    argv = list(step["argv"])
    argv[0] = _step_argv0(argv[0], cwd, tree)
    row: dict[str, Any] = {"argv": argv, "cwd": str(cwd), "log_path": str(log_path)}
    log_path.parent.mkdir(parents=True, exist_ok=True)
    with open(log_path, "wb") as log:
        try:
            proc = subprocess.Popen(  # noqa: S603 - validated argv list, shell=False
                argv,
                cwd=str(cwd),
                env=_step_env(record),
                shell=False,
                stdin=subprocess.DEVNULL,
                stdout=log,
                stderr=subprocess.STDOUT,
                close_fds=True,
                **platform_io.background_process_launch_kwargs(),
            )
        except OSError as exc:
            row.update(rc=None, spawn_error=f"{type(exc).__name__}:{exc}"[:240])
            return row
    with proc:
        record["current_step"] = {"name": step["name"], "pid": proc.pid,
                                  "start_ticks": _start_ticks(proc.pid),
                                  "started_at": _utcnow_iso()}
        _write(path, record)
        try:
            row["rc"] = proc.wait()
        except BaseException:
            platform_io.terminate_process_tree(proc.pid)
            proc.wait()
            raise
    row["pid"] = proc.pid
    return row


def _decide(step: Mapping[str, Any], tree: Path) -> tuple[str, str]:
    """``(value, next)`` read from the step's JSON file; any defect raises HostJobError."""
    name = step["name"]
    target = _beneath(tree, str(step["file"]))
    try:
        size = target.stat().st_size
    except FileNotFoundError as exc:
        raise HostJobError(f"host_job_decide_file_missing:{name}:{step['file']}") from exc
    except OSError as exc:
        raise HostJobError(f"host_job_decide_file_unreadable:{name}:{type(exc).__name__}") from exc
    if size > MAX_DECIDE_FILE_BYTES:
        raise HostJobError(f"host_job_decide_file_too_large:{name}:{size}>{MAX_DECIDE_FILE_BYTES}")
    try:
        document = json.loads(target.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise HostJobError(f"host_job_decide_file_missing:{name}:{step['file']}") from exc
    except (OSError, ValueError, UnicodeError) as exc:
        raise HostJobError(f"host_job_decide_file_unreadable:{name}:{type(exc).__name__}") from exc
    current: Any = document
    for part in step["path"]:
        if isinstance(current, Mapping) and str(part) in current:
            current = current[str(part)]
        elif isinstance(current, list) and (isinstance(part, int) or str(part).isdigit()):
            position = int(part)
            if not 0 <= position < len(current):
                raise HostJobError(f"host_job_decide_path_missing:{name}:{part}")
            current = current[position]
        else:
            raise HostJobError(f"host_job_decide_path_missing:{name}:{part}")
    if isinstance(current, str):
        value = current
    elif current is None or isinstance(current, (bool, int, float)):
        value = json.dumps(current)
    else:
        raise HostJobError(f"host_job_decide_value_not_scalar:{name}")
    mapping = step.get("map") or {}
    if value in mapping:
        return value, str(mapping[value])
    if step.get("default") is not None:
        return value, str(step["default"])
    raise HostJobError(f"host_job_decide_value_unmapped:{name}:{value[:64]}")


def _promote_allowed(relative: str, patterns: Sequence[str]) -> bool:
    return any(
        relative == pattern
        or fnmatch.fnmatchcase(relative, pattern)
        or relative.startswith(pattern.rstrip("/") + "/")
        for pattern in patterns
    )


def _promote_destination(root: Path, relative: str, patterns: Sequence[str]) -> Path:
    """The canonical destination, refused when a link could redirect the copy.

    No existing component below the repository root (parents or the leaf) may
    be a symlink, and the fully resolved destination must still lie inside the
    resolved root AND still match the allow-list.
    """
    parts = PurePosixPath(relative).parts
    for depth in range(1, len(parts) + 1):
        if root.joinpath(*parts[:depth]).is_symlink():
            raise HostJobError(f"host_job_promote_destination_symlink:{relative[:120]}")
    resolved_root = root.resolve()
    resolved = (root / relative).resolve()
    try:
        resolved_relative = resolved.relative_to(resolved_root).as_posix()
    except ValueError as exc:
        raise HostJobError(f"host_job_promote_destination_escapes:{relative[:120]}") from exc
    if not _promote_allowed(resolved_relative, patterns):
        raise HostJobError(f"host_job_promote_outside_allowed:{resolved_relative[:120]}")
    return resolved


def _promote(step: Mapping[str, Any], tree: Path, root: Path, allowed: Iterable[str]) -> list[str]:
    patterns = list(allowed)
    promoted: list[str] = []
    for relative in step["paths"]:
        if not _promote_allowed(relative, patterns):
            raise HostJobError(f"host_job_promote_outside_allowed:{relative[:120]}")
        if (tree / relative).is_symlink():  # the unresolved source: a link is never promoted
            raise HostJobError(f"host_job_promote_source_symlink:{relative[:120]}")
        source = _beneath(tree, relative)
        if not source.is_file():
            raise HostJobError(f"host_job_promote_source_missing:{relative[:120]}")
        destination = _promote_destination(root, relative, patterns)
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source, destination)
        promoted.append(relative)
    return promoted


def _verdict(record: Mapping[str, Any]) -> str:
    attempt = record.get("attempt")
    for row in reversed(record.get("rows") or []):
        if row.get("attempt") == attempt and row.get("kind") == KIND_DECIDE and "value" in row:
            return str(row["value"])
    return str(record.get("state") or "")


def _emit_callback(record: Mapping[str, Any]) -> dict[str, Any]:
    """One manager callback through the outbox emitter; the outcome is always named."""
    binding = record.get("callback")
    state = str(record.get("state") or "")
    verdict = str(record.get("verdict") or "")
    if not isinstance(binding, Mapping):
        return {"state": "not_requested", "verdict": verdict}
    transition = CALLBACK_TRANSITIONS.get(state)
    if transition is None:
        return {"state": "refused", "reason": f"host_job_state_not_terminal:{state}"}
    event_id = f"host_job:{record['job_id']}:{record.get('attempt')}:{verdict}"[:240]
    from . import callback_store, task_store

    # NF-2026-02790: a job completion has its own dedup identity (job + attempt), so it is
    # never swallowed by the bound card's own lifecycle callback in the same claim episode.
    episode_id = callback_store.decision_outcome_episode(
        str(record["job_id"])[:120], str(record.get("attempt"))[:40]
    )

    try:
        conn = task_store._connect(Path(str(record["db_path"])))
        try:
            emitted = callback_store.enqueue_callback(
                conn,
                str(binding["task_id"]),
                str(binding["thread_id"]),
                transition,
                provider=str(binding.get("provider") or ""),
                episode_id=episode_id,
                event_id=event_id,
                request_id=str(record["job_id"]),
            )
        finally:
            conn.close()
    except Exception as exc:  # noqa: BLE001 - recorded as a named error, never a pass
        return {"state": "error", "error": f"{type(exc).__name__}:{exc}"[:240],
                "transition": transition, "verdict": verdict}
    return {
        "state": "emitted" if emitted else "refused",
        "reason": "" if emitted else "callback_store_refused_or_duplicate",
        "transition": transition,
        "event_id": event_id,
        "verdict": verdict,
    }


def _finish(record: dict[str, Any], path: Path) -> dict[str, Any]:
    """Terminal bookkeeping shared by the step loop and cancel: receipt, then callback."""
    record["finished_at"] = record.get("finished_at") or _utcnow_iso()
    record["verdict"] = _verdict(record)
    tree = Path(str(record.get("tree") or ""))
    try:
        record["changed_files"] = _changed_files(tree) if tree.is_dir() else []
    except Exception as exc:  # noqa: BLE001 - an unreadable tree is named, not empty
        record["changed_files"] = None
        record["changed_files_error"] = f"{type(exc).__name__}:{exc}"[:240]
    record["callback_result"] = _emit_callback(record)
    _write(path, record)
    _write(path.with_name(RECEIPT_FILE), _receipt(record))
    return record


def _receipt(record: Mapping[str, Any]) -> dict[str, Any]:
    keep = ("name", "kind", "attempt", "role", "rc", "started_at", "finished_at",
            "wall_seconds", "log_head", "log_tail", "log_truncated", "log_path",
            "value", "next", "promoted", "error", "spawn_error")
    return {
        "schema_id": RECEIPT_SCHEMA_ID,
        "job_id": record.get("job_id"),
        "repository": record.get("repository"),
        "pinned_commit": record.get("pinned_commit"),
        "tree": record.get("tree"),
        "state": record.get("state"),
        "verdict": record.get("verdict"),
        "attempts": record.get("attempt"),
        "failed_step": record.get("failed_step"),
        "error": record.get("error"),
        "steps": [
            {key: row[key] for key in keep if key in row} for row in record.get("rows") or []
        ],
        "changed_files": record.get("changed_files"),
        "callback": record.get("callback_result"),
        "resource": record.get("lease"),
        "queued_at": record.get("queued_at"),
        "finished_at": record.get("finished_at"),
    }


def _append_row(record: dict[str, Any], row: dict[str, Any]) -> None:
    rows = list(record.get("rows") or [])
    rows.append(row)
    record["rows"] = rows[-MAX_ROWS:]


def _execute(
    step: Mapping[str, Any], record: dict[str, Any], path: Path, root: Path, tree: Path, role: str
) -> dict[str, Any]:
    started_wall, started = _utcnow_iso(), time.monotonic()
    row: dict[str, Any] = {"name": step["name"], "kind": step["kind"],
                           "attempt": record.get("attempt"), "role": role,
                           "started_at": started_wall}
    try:
        if step["kind"] == KIND_RUN:
            runs = sum(1 for item in record.get("rows") or [] if item.get("name") == step["name"])
            log_path = path.parent / LOG_DIR / f"{step['name']}.{runs + 1}.log"
            row.update(_run_step(step, tree, log_path, record, path))
            row.update(_excerpt(log_path))
        elif step["kind"] == KIND_DECIDE:
            row["value"], row["next"] = _decide(step, tree)
            row["rc"] = 0
        else:
            row["promoted"] = _promote(step, tree, root, record.get("promote_allowed") or [])
            row["rc"] = 0
    except HostJobError as exc:
        row.update(rc=1, error=str(exc)[:300])
    except OSError as exc:  # a step that cannot run or copy is a failed row, so on_fail runs
        row.update(rc=1, error=f"host_job_step_os_error:{type(exc).__name__}:{exc}"[:300])
    record.pop("current_step", None)
    row["finished_at"] = _utcnow_iso()
    row["wall_seconds"] = round(time.monotonic() - started, 3)
    _append_row(record, row)
    _write(path, record)
    return row


def run_job(path: str | os.PathLike[str]) -> dict[str, Any]:
    """Run the record's steps from ``start_step`` in its tree, holding cpu_heavy."""
    path = Path(path)
    record = _load_path(path)
    root = Path(str(record["repository"]))
    tree = Path(str(record["tree"]))
    record.update(pid=os.getpid(), pid_start_ticks=_start_ticks(os.getpid()),
                  state=STATE_WAITING_RESOURCE)
    _write(path, record)
    steps = list(record.get("steps") or [])
    by_name = {str(step["name"]): index for index, step in enumerate(steps)}
    on_fail = record.get("on_fail")
    try:
        with hub_resource_queue.held(
            Path(str(record["db_path"])),
            hub_resource_queue.CPU_HEAVY,
            f"host_job:{record['job_id']}",
            max_wait_seconds=float(record.get("resource_wait_seconds") or 1),
        ) as lease:
            record.update(lease=lease.as_record(), state=STATE_RUNNING,
                          started_at=_utcnow_iso())
            _write(path, record)
            current = str(record.get("start_step") or steps[0]["name"])
            failed: dict[str, Any] | None = None
            transitions = 0
            while current != END:
                transitions += 1
                if transitions > MAX_TRANSITIONS:
                    record["error"] = f"host_job_transition_budget_exhausted:{MAX_TRANSITIONS}"
                    failed = {"name": current}
                    break
                index = by_name[current]
                row = _execute(steps[index], record, path, root, tree, "step")
                if row.get("rc") != 0:
                    failed = row
                    break
                if steps[index]["kind"] == KIND_DECIDE:
                    current = str(row["next"])
                else:
                    current = str(steps[index].get("next") or _default_next(steps, index, on_fail))
            if failed is not None:
                record["failed_step"] = failed.get("name")
                if on_fail and on_fail != failed.get("name"):
                    _execute(steps[by_name[on_fail]], record, path, root, tree, "on_fail")
            record["state"] = STATE_FAILED if failed is not None else STATE_COMPLETED
    except Exception as exc:  # noqa: BLE001 - any failure must reach the record
        record["state"] = STATE_FAILED
        record["error"] = f"{type(exc).__name__}:{exc}"[:300]
    return _finish(record, path)


# --- status / cancel ---------------------------------------------------------------


def _launcher_record(root: Path, job_id: str) -> Mapping[str, Any]:
    try:
        loaded = recipe_runner._load_status(job_dir(root, job_id) / LAUNCHER_FILE)
    except FileNotFoundError:
        return {}
    return loaded or {}


def _launcher_pid(root: Path, job_id: str) -> int | None:
    pid = _launcher_record(root, job_id).get("pid")
    return pid if isinstance(pid, int) and not isinstance(pid, bool) else None


def _launcher_ticks(root: Path, job_id: str) -> object:
    """The launcher's creation time recorded at spawn (None when it was unreadable)."""
    return _launcher_record(root, job_id).get("start_ticks")


def _start_ticks(pid: int) -> int | None:
    """The creation time of ``pid``, read by the same primitive the cancel fence compares."""
    from . import process_identity

    return process_identity._pid_start_ticks(pid)


def _pid(value: object) -> int | None:
    return value if _valid_pid(value) else None


def _observed_state(root: Path, record: Mapping[str, Any]) -> str:
    """The recorded state, or ``lost`` when no process that could advance it is alive."""
    state = str(record.get("state") or "")
    if state in TERMINAL_STATES:
        return state
    pids = [pid for pid in (_pid(record.get("pid")), _launcher_pid(root, str(record["job_id"])))
            if pid is not None]
    if pids and not any(platform_io.process_is_alive(pid) for pid in pids):
        return STATE_LOST
    return state


def status(
    repo_root: str | os.PathLike[str], job_id: str, *, wait_seconds: float = 0.0
) -> dict[str, Any]:
    """The job's durable record, waiting up to ``wait_seconds`` for a terminal state."""
    root = Path(repo_root).resolve()
    try:
        wait = float(wait_seconds)
    except (TypeError, ValueError):
        wait = 0.0
    wait = max(0.0, min(wait if wait == wait else 0.0, recipe_runner.MAX_STATUS_WAIT_SECONDS))
    deadline = time.monotonic() + wait
    while True:
        record = _load(root, job_id)
        observed = _observed_state(root, record)
        if observed in TERMINAL_STATES or time.monotonic() >= deadline:
            return {"ok": True, **record, "state": observed}
        time.sleep(min(0.5, max(0.0, deadline - time.monotonic())))


def _fenced_terminate(
    label: str, pid: int | None, recorded_ticks: object,
    killed: dict[str, bool], skipped: dict[str, str],
) -> None:
    """Kill ``pid``'s tree only when its creation time still matches the recorded one.

    The identity verdict is ``process_identity._pid_identity_evidence`` -- the
    repository's one PID-reuse fence -- so a recycled PID, an unknown recorded
    time or an unreadable live time is skipped and named, never signalled.
    """
    if pid is None:
        return
    from . import process_identity

    if not isinstance(recorded_ticks, int) or isinstance(recorded_ticks, bool):
        skipped[label] = "start_ticks_unknown"
        return
    evidence = process_identity._pid_identity_evidence(pid, recorded_ticks)
    if evidence.verdict is not process_identity.PidIdentityVerdict.MATCH:
        skipped[label] = f"{evidence.verdict.value}:{evidence.operation}"[:120]
        return
    killed[label] = platform_io.terminate_process_tree(pid)


def cancel(repo_root: str | os.PathLike[str], job_id: str) -> dict[str, Any]:
    """Kill the job's process trees, mark it cancelled and keep its record and tree."""
    root = Path(repo_root).resolve()
    record = _load(root, job_id)
    if record.get("state") in TERMINAL_STATES:
        raise HostJobError(f"host_job_already_terminal:{record.get('state')}")
    # The child first, so it cannot react to its step dying by running on_fail;
    # then re-read the record it can no longer change and kill the step's tree
    # (on POSIX the step leads its own session, outside the child's group).
    # Every kill is fenced on the creation time recorded at spawn.
    killed: dict[str, bool] = {}
    skipped: dict[str, str] = {}
    # The step seen before any kill: the child may clear current_step between
    # here and the re-read, and that step's tree must still be killed.
    seen_step = record.get("current_step") if isinstance(record.get("current_step"), Mapping) else {}
    _fenced_terminate("launcher", _launcher_pid(root, job_id), _launcher_ticks(root, job_id),
                      killed, skipped)
    _fenced_terminate("child", _pid(record.get("pid")), record.get("pid_start_ticks"),
                      killed, skipped)
    record = _load(root, job_id)
    if record.get("state") in TERMINAL_STATES:
        # The job finished between the kill and this re-read: its own terminal
        # record, receipt and callback stand; cancel neither rewrites nor re-emits.
        return {"ok": True, **record}
    step = record.get("current_step") if isinstance(record.get("current_step"), Mapping) else {}
    step = step or seen_step
    _fenced_terminate("step", _pid(step.get("pid")), step.get("start_ticks"), killed, skipped)
    # A kill skipped for any reason other than a proven PID mismatch may leave
    # that process running: keep the lease and the running record, refuse.
    unverified = sorted(f"{label}={why}" for label, why in skipped.items() if not why.startswith("mismatch:"))
    if unverified:
        raise HostJobError("host_job_cancel_unverified:" + ",".join(unverified)[:200])
    lease = record.get("lease")
    if isinstance(lease, Mapping) and isinstance(lease.get("entry_id"), int):
        hub_resource_queue.release(Path(str(record["db_path"])), int(lease["entry_id"]))
    record.pop("current_step", None)
    record.update(
        state=STATE_CANCELLED,
        cancelled_at=_utcnow_iso(),
        cancelled_step=step.get("name"),
        cancelled_pids=killed,
        cancelled_pids_skipped=skipped,
    )
    finished = _finish(record, record_path(root, job_id))
    return {"ok": True, **finished}


# --- manager tool replies ------------------------------------------------------------


def _refusal(exc: BaseException) -> dict[str, Any]:
    reason = exc.reason if isinstance(exc, HostJobError) else type(exc).__name__
    return {"ok": False, "schema_id": SCHEMA_ID, "reason_code": reason, "error": str(exc)[:300]}


def start_reply(repo_root: str | os.PathLike[str], **kwargs: Any) -> dict[str, Any]:
    try:
        return start(repo_root, **kwargs)
    except (HostJobError, hub_resource_queue.ResourceQueueError, OSError) as exc:
        return _refusal(exc)
    except Exception as exc:  # noqa: BLE001 - a named refusal, never an empty pass
        return _refusal(exc)


def status_reply(repo_root: str | os.PathLike[str], job_id: str, wait_seconds: float = 0) -> dict[str, Any]:
    try:
        return status(repo_root, job_id, wait_seconds=wait_seconds)
    except (HostJobError, OSError) as exc:
        return _refusal(exc)


def cancel_reply(repo_root: str | os.PathLike[str], job_id: str) -> dict[str, Any]:
    try:
        return cancel(repo_root, job_id)
    except (HostJobError, hub_resource_queue.ResourceQueueError, OSError) as exc:
        return _refusal(exc)


def _detached_main(argv: list[str]) -> int:
    args = list(argv)
    if args and args[0] == "--detached-job":
        args = args[1:]
    if len(args) != 1:
        return 2
    try:
        record = run_job(Path(args[0]))
    except Exception:  # noqa: BLE001 - the record was unreadable; nothing to update
        return 2
    return 0 if record.get("state") == STATE_COMPLETED else 1


if __name__ == "__main__":
    raise SystemExit(_detached_main(sys.argv[1:]))


__all__ = [
    "END",
    "HOST_JOBS_REL",
    "HostJobError",
    "KIND_DECIDE",
    "KIND_PROMOTE",
    "KIND_RUN",
    "RECEIPT_SCHEMA_ID",
    "SCHEMA_ID",
    "STATE_CANCELLED",
    "STATE_COMPLETED",
    "STATE_FAILED",
    "STATE_LOST",
    "TERMINAL_STATES",
    "cancel",
    "cancel_reply",
    "discard_tree",
    "job_dir",
    "parse_spec",
    "receipt_path",
    "record_path",
    "resolve_commit",
    "run_job",
    "start",
    "start_reply",
    "status",
    "status_reply",
    "validate_argv",
]
