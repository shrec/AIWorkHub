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
import hashlib
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import time
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from typing import Any, Iterable, Iterator, Mapping, Sequence

from . import hub_resource_queue, platform_io, recipe_runner, tool_recipes, validation_stall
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
RECONCILE_LOCK_FILE = ".reconcile.lock"
JOB_LOCK_FILE = ".job.lock"
LOG_DIR = "logs"
# NF-2026-01018: a candidate job's declared outputs are copied here, outside its tree.
OUTPUT_DIR = "outputs"
MAX_OUTPUTS = 32
MAX_OUTPUT_BYTES = 64 * 1024 * 1024
# One registration file per gating job, under a directory keyed by its task.
GATES_REL = (".aiworkhub", "runtime", "host_job_gates")
HOST_CHECK_PENDING = "host_check_pending"
HOST_CHECK_FAILED = "host_check_failed"
HOST_JOB_EVIDENCE_EVENT = "host_job_evidence"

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
DEFAULT_LIST_JOBS = 50
MAX_LIST_JOBS = 200
# A launch takes well under a second; a job still queued with no recorded runner after
# this long was abandoned by a server that died before it spawned the child.
QUEUED_LAUNCH_SECONDS = 120.0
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
    (no newline or backtick; an operator character only inside an argument of a
    native program, never of a batch file); the argv is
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
    repo_root: str | os.PathLike[str] | None = None,
) -> dict[str, Any]:
    """Normalise and validate one job spec; every refusal names its cause.

    ``repo_root`` is the canonical repository whose recipe store resolves a
    ``run`` step's ``recipe`` reference (NF-2026-02907); without it such a step
    is refused.
    """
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
            if raw.get("recipe") is not None:  # NF-2026-02907: a stored recipe, pinned here
                if raw.get("argv") is not None:
                    raise HostJobError(f"host_job_recipe_and_argv:{name}")
                step["recipe"] = _recipe_step(raw, name, repo_root)
            else:
                step["argv"] = validate_argv(raw.get("argv"), step=name)
            if raw.get("cwd") not in (None, "", "."):
                step["cwd"] = _relative(raw.get("cwd"), "cwd")
            if raw.get("resources") is not None:
                step["resources"] = _declared_resources(raw["resources"])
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


def _next_after(
    steps: Sequence[Mapping[str, Any]], index: int, row: Mapping[str, Any], on_fail: str | None
) -> str:
    """The step that follows ``steps[index]`` once ``row`` finished it with rc 0."""
    if steps[index]["kind"] == KIND_DECIDE:
        return str(row["next"])
    return str(steps[index].get("next") or _default_next(steps, index, on_fail))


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


def _pin_artifacts(root: Path, job_id: str) -> dict[str, str]:
    """The artifact manifest as it is now (NF-2026-02906), pinned like the commit.

    Read from the canonical tree, because the manifest may be untracked there.
    The digests are pinned in the store under ``job_id`` before the presence
    check, so a gc after a manifest change cannot remove a blob this job mounts
    on a later attempt or resume; :func:`discard_tree` unpins.  Only an absent
    blob is refused here; the job child verifies the bytes.
    """
    from . import artifact_store

    try:
        entries = artifact_store.load_manifest(root)
        if entries:
            artifact_store.pin(root, job_id, entries.values())
            try:
                artifact_store.require_present(root, entries)
            except artifact_store.ArtifactStoreError:
                artifact_store.unpin(root, job_id)
                raise
    except artifact_store.ArtifactStoreError as exc:
        raise HostJobError(str(exc)) from exc
    return entries


def _unpin_artifacts(root: Path, job_id: str) -> None:
    """Release the gc pin :func:`_pin_artifacts` took; absent is fine."""
    from . import artifact_store

    try:
        artifact_store.unpin(root, job_id)
    except artifact_store.ArtifactStoreError as exc:
        raise HostJobError(str(exc)) from exc


def _mount_artifacts(root: Path, tree: Path, entries: Mapping[str, str]) -> list[dict[str, str]]:
    """Verify and mount the pinned artifacts read-only; any defect fails the job."""
    from . import artifact_store, worker_workspace

    try:
        return artifact_store.mount(
            root, tree, entries, run=worker_workspace._run,
            timeout=worker_workspace.WORKTREE_CREATE_TIMEOUT_SECONDS,
        )
    except artifact_store.ArtifactStoreError as exc:
        raise HostJobError(str(exc)) from exc


# --- the sealed candidate (NF-2026-01018) ---------------------------------------------

_IDENTITY_KEYS = ("request_id", "task_id", "candidate_sha256")
_CANDIDATE_IDENTITY_SCHEMA = "aiworkhub.host_job_candidate.v1"
_EVIDENCE_SCHEMA_ID = "aiworkhub.host_job_evidence.v1"
_REVIEW_READY = "review_ready"
_GATE_FILE_RE = re.compile(r"^[0-9]{20}_([0-9a-f]{32})\.json$")


def _candidate_refused(reason: str) -> HostJobError:
    return HostJobError(f"host_job_candidate_refused:{reason}")


def _candidate_identity(request_id: str, task_id: str, files: Mapping[str, Any]) -> dict[str, Any]:
    """The candidate's identity: its request, its task and its sealed path hashes."""
    rows = [{"path": str(path), "sha256": str(digest or "")} for path, digest in sorted(files.items())]
    canonical = json.dumps(
        {"schema": _CANDIDATE_IDENTITY_SCHEMA, "request_id": request_id, "task_id": task_id,
         "files": rows},
        sort_keys=True, separators=(",", ":"),
    )
    return {"request_id": request_id, "task_id": task_id,
            "candidate_sha256": hashlib.sha256(canonical.encode("utf-8")).hexdigest()}


def review_candidate_identity(
    task_id: str, *, repo: str | os.PathLike[str] | None = None
) -> dict[str, Any]:
    """The identity of ``task_id``'s current sealed candidate, read from its card.

    Read through the task store only, so the accept gate never depends on the
    process manager; a card that does not name one sealed candidate refuses.
    """
    from . import core, task_store

    root = Path(repo) if repo is not None else Path(core.repo_root())
    try:
        card = task_store.get_task(root, task_id)
    except Exception as exc:  # noqa: BLE001 - an unreadable card is named, never a pass
        raise HostJobError(f"host_job_candidate_card_unreadable:{type(exc).__name__}") from exc
    review = card.get("terminal_review") if isinstance(card, Mapping) else None
    evidence = review.get("evidence") if isinstance(review, Mapping) else None
    workspace = evidence.get("workspace") if isinstance(evidence, Mapping) else None
    files = evidence.get("changed_path_hashes") if isinstance(evidence, Mapping) else None
    request_id = str(workspace.get("request_id") or "") if isinstance(workspace, Mapping) else ""
    if not request_id or not isinstance(files, Mapping) or not files:
        raise HostJobError("host_job_candidate_identity_missing")
    return _candidate_identity(request_id, str(task_id), files)


def _sealed_candidate(root: Path, request_id: object) -> dict[str, Any]:
    """The review_ready candidate of ``request_id``, resolved and hash-checked.

    The resolver is the one Source Graph uses for ``candidate_overlay``; it also
    reads a validation_failed candidate, which a host job never measures.
    """
    if not isinstance(request_id, str) or not request_id.strip():
        raise _candidate_refused("request_id_required")
    from . import manager_ai_tools, process_launcher

    request_id = request_id.strip()
    try:
        resolved = manager_ai_tools._resolve_review_candidate(request_id)
    except manager_ai_tools._CandidateOverlayError as exc:
        raise _candidate_refused(exc.reason) from exc
    manager = process_launcher.default_manager()
    if Path(manager.repo).resolve() != root:
        raise _candidate_refused("candidate_repository_mismatch")
    try:
        card = process_launcher._parse_card(manager._show_task(resolved.task_id), resolved.task_id)
    except Exception as exc:  # noqa: BLE001 - a named refusal, never a pass
        raise _candidate_refused("candidate_task_lookup_failed") from exc
    if str(card.get("terminal_substatus") or "") != _REVIEW_READY:
        raise _candidate_refused("candidate_not_review_ready")
    files = {str(path): digest for path, digest in resolved.hashes.items()}
    return {**_candidate_identity(request_id, resolved.task_id, files),
            "path": str(resolved.path), "files": files}


def _candidate_options(
    spec: Mapping[str, Any], *, candidate: object, gate: object, outputs: object, commit: object
) -> list[str]:
    """The declared output paths; every contradictory option is refused by name."""
    if not isinstance(gate, bool):
        raise HostJobError("host_job_gate_invalid")
    if candidate is None:
        if gate or outputs is not None:
            raise HostJobError("host_job_gate_and_outputs_need_candidate")
        return []
    if not isinstance(commit, str) or commit.strip() != "HEAD":
        raise HostJobError("host_job_candidate_excludes_commit")
    if any(step["kind"] == KIND_PROMOTE for step in spec["steps"]):
        raise HostJobError("host_job_candidate_cannot_promote")
    if outputs is None:
        return []
    if not isinstance(outputs, (list, tuple)) or len(outputs) > MAX_OUTPUTS:
        raise HostJobError(f"host_job_outputs_invalid:max={MAX_OUTPUTS}")
    return sorted({_relative(item, "output_path") for item in outputs})


def _canonical_delta(root: Path) -> list[str]:
    """Canonical's uncommitted delta, listed by the combined validation tree's own reader."""
    from . import worker_workspace

    try:
        tracked, untracked = worker_workspace._canonical_worktree_delta_split(root)
    except worker_workspace.WorkspaceError as exc:
        raise HostJobError(f"host_job_canonical_delta_unreadable:{exc}"[:300]) from exc
    return sorted(set(tracked) | set(untracked))


def _file_digest(path: Path) -> str | None:
    """sha256 of a regular file, None when absent; a link or directory never matches a hash."""
    if path.is_symlink():
        return "symlink"
    if not path.exists():
        return None
    if not path.is_file():
        return "not_a_regular_file"
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        while chunk := handle.read(_LOG_HASH_CHUNK):
            digest.update(chunk)
    return digest.hexdigest()


def _candidate_drift(tree: Path, files: Mapping[str, Any]) -> str | None:
    """The first sealed path whose bytes in ``tree`` differ from its sealed hash."""
    for relative, digest in sorted(files.items()):
        if _file_digest(tree / str(relative)) != (digest or None):
            return str(relative)
    return None


def _compose_candidate(root: Path, tree: Path, sealed: Mapping[str, Any]) -> None:
    """HEAD, then canonical's uncommitted delta, then the candidate's paths last.

    The overlay of ``worker_workspace.create_combined_validation_workspace``;
    every candidate path is re-hashed in the tree after the copy.
    """
    from . import worker_workspace

    delta = _canonical_delta(root)
    if len(delta) > worker_workspace.MAX_SEED_FILES:
        raise HostJobError(
            f"host_job_canonical_delta_too_large:{len(delta)}>{worker_workspace.MAX_SEED_FILES}"
        )
    source = Path(str(sealed["path"]))
    try:
        for relative in delta:
            worker_workspace._overlay_regular_path(root, tree, relative)
        for relative in sorted(sealed["files"]):
            worker_workspace._overlay_regular_path(source, tree, str(relative))
    except worker_workspace.WorkspaceError as exc:
        raise HostJobError(f"host_job_candidate_compose_failed:{exc}"[:300]) from exc
    drifted = _candidate_drift(tree, sealed["files"])
    if drifted is not None:
        raise HostJobError(f"host_job_candidate_drifted:{drifted}")


def _collect_output(root: Path, job_id: str, tree: Path, relative: str) -> dict[str, Any]:
    source = tree / relative
    if source.is_symlink() or not source.is_file():
        raise HostJobError(f"host_job_output_missing:{relative[:120]}")
    _beneath(tree, relative)
    size = source.stat().st_size
    if size > MAX_OUTPUT_BYTES:
        raise HostJobError(f"host_job_output_too_large:{relative[:120]}:{size}>{MAX_OUTPUT_BYTES}")
    stored = job_dir(root, job_id) / OUTPUT_DIR / relative
    stored.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(source, stored)
    return {"path": relative, "bytes": stored.stat().st_size, "sha256": _file_digest(stored),
            "stored_path": str(stored)}


def _settle_candidate(record: dict[str, Any], root: Path, tree: Path) -> None:
    """A green run counts only on the candidate bytes it measured, with its outputs filed."""
    drifted = _candidate_drift(tree, record["candidate"].get("files") or {})
    if drifted is not None:
        raise HostJobError(f"host_job_candidate_tree_changed:{drifted}")
    record["candidate_outputs"] = [
        _collect_output(root, str(record["job_id"]), tree, str(relative))
        for relative in record.get("outputs") or []
    ]


# --- the accept gate (NF-2026-01018) ---------------------------------------------------


def _gate_dir(root: Path, task_id: str) -> Path:
    return Path(root).joinpath(*GATES_REL, hashlib.sha256(str(task_id).encode("utf-8")).hexdigest()[:32])


def _gate_files(root: str | os.PathLike[str], task_id: str) -> list[Path]:
    """The task's gate registrations, oldest first; an unreadable directory raises OSError."""
    try:
        names = os.listdir(_gate_dir(Path(root), task_id))
    except FileNotFoundError:
        return []
    return [_gate_dir(Path(root), task_id) / name for name in sorted(names) if _GATE_FILE_RE.match(name)]


def gate_registered(repo_root: str | os.PathLike[str], task_id: str) -> bool:
    try:
        return bool(_gate_files(repo_root, task_id))
    except OSError:  # unreadable is never "no gate"
        return True


def _register_gate(root: Path, job_id: str, record: Mapping[str, Any]) -> None:
    """Make ``job_id`` the newest host check of its candidate (a resume re-registers)."""
    candidate = record["candidate"]
    task_id = str(candidate["task_id"])
    directory = _gate_dir(root, task_id)
    directory.mkdir(parents=True, exist_ok=True)
    target = directory / f"{time.time_ns():020d}_{job_id}.json"
    _write(target, {"schema_id": SCHEMA_ID, "job_id": job_id, "registered_at": _utcnow_iso(),
                    **{key: candidate[key] for key in _IDENTITY_KEYS}})
    for old in _gate_files(root, task_id):  # written first: never a moment with no registration
        if old != target and old.name.endswith(f"_{job_id}.json"):
            old.unlink(missing_ok=True)


def _gate_resume_steps(record: Mapping[str, Any], step: str) -> None:
    """A gating job resumes only at or before its first unfinished step, never past it."""
    if not record.get("gate"):
        return
    names = [str(item["name"]) for item in record.get("steps") or []
             if item["name"] != record.get("on_fail")]
    try:
        first = _first_unfinished_step(record)
    except HostJobError:  # the rows cannot be replayed: only a full rerun measures it
        first = names[0] if names else END
    if first == END:
        return
    if step not in names or first not in names or names.index(step) > names.index(first):
        raise HostJobError(f"host_job_gate_resume_skips_steps:{step[:64]}>{first[:64]}")


def _host_check(
    error: str, task_id: str, detail: str, identity: Mapping[str, Any] | None = None,
    job_id: str | None = None,
) -> dict[str, Any]:
    return {"ok": False, "error": error, "detail": detail[:300], "task_id": task_id,
            "request_id": (identity or {}).get("request_id"),
            "candidate_sha256": (identity or {}).get("candidate_sha256"), "job_id": job_id,
            "hint": "start or rerun aiworkhub_manager_host_job_start(candidate=<request_id>,"
                    " gate=true) and accept once it finished green on this candidate"}


def _host_check_state(root: Path, task_id: str) -> dict[str, Any] | None:
    files = _gate_files(root, task_id)
    if not files:
        return None
    try:
        identity = review_candidate_identity(task_id, repo=root)
    except HostJobError as exc:
        return _host_check(HOST_CHECK_FAILED, task_id, str(exc))
    latest: str | None = None
    for path in files:
        try:
            registration = json.loads(path.read_text(encoding="utf-8"))
            job_id = _job_id(registration.get("job_id") if isinstance(registration, Mapping) else None)
        except (OSError, ValueError, HostJobError):
            return _host_check(HOST_CHECK_FAILED, task_id,
                               f"host_job_gate_registration_unreadable:{path.name}", identity)
        if registration.get("candidate_sha256") == identity["candidate_sha256"]:
            latest = job_id
    if latest is None:
        return _host_check(HOST_CHECK_PENDING, task_id, "no_host_check_on_this_candidate", identity)
    try:
        record = _load(root, latest)
    except (HostJobError, OSError) as exc:
        return _host_check(HOST_CHECK_FAILED, task_id, str(exc), identity, latest)
    state = _observed_state(root, record)
    if state not in TERMINAL_STATES:
        return _host_check(HOST_CHECK_PENDING, task_id, state, identity, latest)
    measured = record.get("candidate")
    if state == STATE_COMPLETED and isinstance(measured, Mapping) \
            and measured.get("candidate_sha256") == identity["candidate_sha256"]:
        return None
    cause = record.get("failed_step") or record.get("error") or ""
    return _host_check(HOST_CHECK_FAILED, task_id, f"{state}:{cause}", identity, latest)


def host_check_refusal(
    task_id: str, *, repo: str | os.PathLike[str] | None = None
) -> dict[str, Any] | None:
    """Why the accept of ``task_id`` must wait for its host check, or None.

    None when no gating job was ever registered for the task, or when the newest
    one on the CURRENT candidate digest finished green; a new digest, a running
    or red job and any unreadable state refuse.
    """
    from . import core

    try:
        root = Path(repo) if repo is not None else Path(core.repo_root())
        return _host_check_state(root, str(task_id))
    except Exception as exc:  # noqa: BLE001 - an unreadable gate refuses, never passes
        return _host_check(HOST_CHECK_FAILED, str(task_id), f"host_check_unreadable:{type(exc).__name__}")


def gate_refusal(
    task_id: str, request_id: str = "", *, manager_correction: object = None,
    repo: str | os.PathLike[str] | None = None,
) -> dict[str, Any] | None:
    """The accept-side check: :func:`host_check_refusal`, plus corrected bytes no job measured."""
    from . import core

    refusal = host_check_refusal(task_id, repo=repo)
    if refusal is None and manager_correction is not None:
        root = Path(repo) if repo is not None else Path(core.repo_root())
        if gate_registered(root, task_id):
            refusal = _host_check(HOST_CHECK_FAILED, str(task_id), "manager_correction_bytes_not_measured")
    if refusal is not None and request_id:
        refusal["request_id"] = request_id
    return refusal


def attach_host_job_evidence(
    repo_root: str | os.PathLike[str], task_id: str, payload: Mapping[str, Any]
) -> None:
    """File one host-job evidence event on the candidate's task."""
    from . import callback_store, core

    conn = core._canonical_connect(repo=Path(repo_root))
    try:
        callback_store.append_event(conn, str(task_id), HOST_JOB_EVIDENCE_EVENT, "host_job", dict(payload))
    finally:
        conn.close()


def _attach_candidate_evidence(record: dict[str, Any], path: Path) -> None:
    """Bind the receipt's bytes and the outputs to the candidate; a failure is named, not raised."""
    candidate = record["candidate"]
    receipt = path.with_name(RECEIPT_FILE)
    try:
        reference = {"path": str(receipt), "sha256": _file_digest(receipt)}
        payload = {
            "schema_id": _EVIDENCE_SCHEMA_ID, "job_id": record.get("job_id"),
            "attempt": record.get("attempt"), **{key: candidate.get(key) for key in _IDENTITY_KEYS},
            "gate": bool(record.get("gate")), "state": record.get("state"),
            "verdict": record.get("verdict"), "error": record.get("error"), "receipt": reference,
            "outputs": list(record.get("candidate_outputs") or []),
        }
        attach_host_job_evidence(str(record["repository"]), str(candidate["task_id"]), payload)
    except Exception as exc:  # noqa: BLE001 - the job's own verdict stands
        record["candidate_evidence"] = {"state": "error", "error": f"{type(exc).__name__}:{exc}"[:240]}
        return
    record["candidate_evidence"] = {"state": "attached", "event": HOST_JOB_EVIDENCE_EVENT,
                                    "receipt": reference}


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
    # A terminal job with its tree can still be resumed (_resume_block), and a
    # resume mounts the digests pinned at start; discarding the tree is the one
    # point after which it never mounts again, so its gc pin ends here.
    _unpin_artifacts(root, job_id)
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


def _checkpoint_digest(record: Mapping[str, Any]) -> str:
    """What the finished rows were produced by: same digest, same commit and step graph."""
    identity = {key: record.get(key) for key in ("pinned_commit", "steps", "on_fail", "promote_allowed")}
    for key in ("artifacts", "candidate", "outputs"):
        if key in record:  # absent in a job without them: its digest is unchanged
            identity[key] = record[key]
    canonical = json.dumps(identity, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


@contextmanager
def _job_lock(root: Path, job_id: str) -> Iterator[None]:
    """One cancel, manual resume or restart reconcile at a time, across processes.

    Not reentrant. The wait is ``lock_fd``'s own bound; a holder that outlasts it
    surfaces as ``AdvisoryLockTimeout`` (an OSError), never as a second owner.
    """
    _load(root, job_id)  # an unknown job is refused before the lock file creates its directory
    lock = platform_io.open_lock_file(job_dir(root, job_id) / JOB_LOCK_FILE)
    try:
        platform_io.lock_fd(lock, blocking=True)
        try:
            yield
        finally:
            platform_io.unlock_fd(lock)
    finally:
        os.close(lock)


# --- start / resume --------------------------------------------------------------


def _wait_limit(value: object) -> float:
    """The queue's own limit check, refused under this module's stable code."""
    try:
        return hub_resource_queue.wait_limit(value)
    except hub_resource_queue.ResourceQueueError as exc:
        raise HostJobError(f"host_job_resource_wait_invalid:{value!r}"[:80]) from exc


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
    """Launch the detached child exactly the way recipe_runner launches its own.

    NF-2026-02928: the runner starts below normal priority, like every validation, so a
    CPU-heavy host job (whose steps inherit the class) cannot starve concurrent
    validations. Priority changes scheduling only, never results or exit codes.
    """
    env = dict(os.environ)
    env["PYTHONPATH"] = str(Path(__file__).resolve().parent.parent)
    argv = [sys.executable, "-P", "-m", "aiworkhub.host_job", "--detached-job", str(path)]
    launch_kwargs: dict[str, Any] = dict(platform_io.background_process_launch_kwargs())
    # Windows: the class bit joins the headless/detach flags; POSIX: background_creationflags() is 0.
    launch_kwargs["creationflags"] = (
        int(launch_kwargs.get("creationflags") or 0) | validation_stall.background_creationflags()
    )
    if not launch_kwargs["creationflags"]:
        del launch_kwargs["creationflags"]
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
            **launch_kwargs,
        )
    # POSIX: best effort niceness after spawn (a no-op on Windows); never fails the start.
    try:
        validation_stall.lower_background_priority(process.pid)
    except Exception:  # noqa: BLE001 - priority is scheduling only, never a start failure
        pass
    _write(path.with_name(LAUNCHER_FILE), {"pid": process.pid,
                                           "start_ticks": _start_ticks(process.pid),
                                           "spawned_at": _utcnow_iso()})
    return int(process.pid)


def _declared_resources(value: object) -> dict[str, Any]:
    """The queue's own declaration check, refused under this module's stable code."""
    try:
        return hub_resource_queue.resource_request(value).as_record()
    except hub_resource_queue.ResourceQueueError as exc:
        raise HostJobError(f"host_job_resources_invalid:{exc}"[:200]) from exc


def _step_resources(steps: Sequence[Mapping[str, Any]]) -> dict[str, Any] | None:
    """The job's need from its ``run`` steps' own ``resources``: the largest of each.

    Steps run one at a time, so the largest covers them all -- but only when
    every ``run`` step declared; a partial declaration is refused by name.
    """
    runs = [step for step in steps if step["kind"] == KIND_RUN]
    declared = [step["resources"] for step in runs if "resources" in step]
    if not declared:
        return None
    silent = next((step["name"] for step in runs if "resources" not in step), None)
    if silent is not None:
        raise HostJobError(f"host_job_resources_undeclared_step:{silent}")
    return {key: max(item[key] for item in declared) for key in hub_resource_queue.REQUEST_KEYS}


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
    resources: object = None,
    candidate: str | None = None,
    gate: bool = False,
    outputs: object = None,
    spawn: bool = True,
) -> dict[str, Any]:
    """Queue a new job (or resume one in its same tree) and return at once.

    NF-2026-01003: ``resources`` declares the job's ``{ram_gb, cores, gpu}``;
    without it the ``run`` steps' own ``resources`` count (``_step_resources``).
    A job that declares neither holds cpu_heavy exclusively.

    NF-2026-01018: ``candidate=<request_id>`` runs the job on that review_ready
    request's sealed candidate composed over canonical (HEAD, its uncommitted
    delta, then the candidate's paths, digest-verified); ``gate=True`` makes
    the job a host check the accept of that exact candidate waits for, and
    ``outputs`` names tree files filed with the candidate's evidence.
    """
    root = Path(repo_root)
    if not root.is_dir():
        raise HostJobError(f"host_job_repository_invalid:{root}")
    root = root.resolve()
    wait = None if resource_wait_seconds is None else _wait_limit(resource_wait_seconds)
    declared = None if resources is None else _declared_resources(resources)
    if resume_job_id is not None or resume_from is not None:
        if candidate is not None or gate or outputs is not None:
            raise HostJobError("host_job_resume_excludes_candidate_options")
        if not isinstance(resume_job_id, str) or not isinstance(resume_from, str):
            raise HostJobError("host_job_resume_needs_job_id_and_from")
        with _job_lock(root, resume_job_id):
            return _resume(
                root, resume_job_id, resume_from, spawn=spawn, wait=wait, resources=declared
            )
    # NF-2026-02907: recipe steps resolve against the CANONICAL store, never a candidate.
    spec = parse_spec(steps, on_fail=on_fail, promote_allowed=promote_allowed, repo_root=root)
    output_paths = _candidate_options(spec, candidate=candidate, gate=gate, outputs=outputs,
                                      commit=commit)
    if declared is None:
        declared = _step_resources(spec["steps"])
    binding = _callback_binding(callback)
    if wait is None:
        from . import host_validation_stage

        wait = float(host_validation_stage.DEFAULT_RESOURCE_WAIT_SECONDS)
    database = Path(db_path) if db_path is not None else hub_resource_queue.default_db_path(root)
    sealed = None if candidate is None else _sealed_candidate(root, candidate)
    oid = resolve_commit(root, commit)
    job_id = uuid.uuid4().hex
    artifacts = _pin_artifacts(root, job_id)
    try:
        tree = _create_tree(root, job_id, oid)
    except BaseException:
        _unpin_artifacts(root, job_id)  # no record will ever name this pin
        raise
    if sealed is not None:
        try:
            _compose_candidate(root, tree, sealed)
        except BaseException:
            from . import worker_workspace

            try:  # the refusal stands; a cleanup residue must not replace its cause
                worker_workspace.cleanup_workspace(root, *_tree_paths(root, job_id))
            finally:
                _unpin_artifacts(root, job_id)
            raise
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
    if artifacts:
        record["artifacts"] = artifacts
    if sealed is not None:
        record.update(candidate=sealed, gate=bool(gate), outputs=output_paths)
    record["checkpoint_digest"] = _checkpoint_digest(record)
    if declared is not None:
        record["resources"] = declared
    if binding is not None:
        record["callback"] = binding
    _write(path, record)
    reply = {"ok": True, "schema_id": SCHEMA_ID, "job_id": job_id, "state": STATE_QUEUED,
             "pinned_commit": oid, "tree": str(tree), "record_path": str(path)}
    if sealed is not None:
        reply.update(candidate={key: sealed[key] for key in _IDENTITY_KEYS}, gate=bool(gate))
        if gate:
            try:
                _register_gate(root, job_id, record)
            except OSError as exc:  # never a queued gating job the accept cannot see
                record.update(state=STATE_FAILED, finished_at=_utcnow_iso(),
                              error=f"host_job_gate_register_failed:{type(exc).__name__}"[:240])
                _write(path, record)
                raise HostJobError(f"host_job_gate_register_failed:{type(exc).__name__}") from exc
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


def _resume_block(state: str, record: Mapping[str, Any]) -> str | None:
    """Why a job in observed ``state`` cannot be resumed, or None when it can."""
    if state not in TERMINAL_STATES:
        return f"host_job_still_active:{state}"
    tree = str(record.get("tree") or "")
    if not tree or record.get("tree_discarded_at") or not Path(tree).is_dir():
        return "host_job_tree_missing"
    return None


def _resume(
    root: Path, job_id: str, step: str, *, spawn: bool, wait: float | None = None,
    resources: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Queue a new attempt from ``step``; the caller holds the job's ``_job_lock``.

    ``wait`` replaces the recorded value; ``None`` keeps it. The recorded
    ``resources`` always stay: an equal ``resources`` is accepted, any other refused.
    """
    record = _load(root, job_id)
    blocked = _resume_block(_observed_state(root, record), record)
    if blocked:
        raise HostJobError(blocked)
    names = [str(item["name"]) for item in record.get("steps") or []]
    if step not in names:
        raise HostJobError(f"host_job_resume_step_unknown:{step[:64]}")
    _gate_resume_steps(record, step)
    tree = Path(str(record["tree"]))
    # The previous attempt's terminal fields go, so this attempt reports only itself.
    for key in ("finished_at", "error", "current_step", "failed_step", "verdict", "lease", "pid",
                "pid_start_ticks", "cancelled_at", "cancelled_step", "cancelled_pids",
                "cancelled_pids_skipped", "changed_files_error", "needs_manual_resume",
                "failure_reason", "artifact_mounts", "candidate_outputs", "candidate_evidence"):
        record.pop(key, None)
    if wait is not None:
        record["resource_wait_seconds"] = wait
    if resources is not None and dict(resources) != record.get("resources"):
        # The job keeps the declaration it queued with; a different one is refused, not applied.
        raise HostJobError("host_job_resume_resources_conflict")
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
    if record.get("gate"):  # the new attempt is the newest check of its candidate
        _register_gate(root, job_id, record)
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
    step: Mapping[str, Any], tree: Path, log_path: Path, record: dict[str, Any], path: Path,
    role: str = "step", *, argv: Sequence[str] | None = None, append: bool = False,
) -> dict[str, Any]:
    """Spawn one validated argv (the step's own, or a pinned recipe's) in the tree.

    ``append`` keeps one log per row when a recipe pipeline runs several argvs.
    """
    cwd = _beneath(tree, str(step.get("cwd") or ".")) if step.get("cwd") else tree
    argv = list(step["argv"] if argv is None else argv)
    argv[0] = _step_argv0(argv[0], cwd, tree)
    row: dict[str, Any] = {"argv": argv, "cwd": str(cwd), "log_path": str(log_path)}
    log_path.parent.mkdir(parents=True, exist_ok=True)
    with open(log_path, "ab" if append else "wb") as log:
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
        record["current_step"] = {"name": step["name"], "role": role, "pid": proc.pid,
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


# --- recipe steps (NF-2026-02907) ----------------------------------------------------
#
# A ``run`` step may name a stored recipe (``recipe:<id>[@v][#digest] [k=v ...]`` or
# a bare id plus JSON ``params``) instead of argv. ``parse_spec`` resolves it from
# the CANONICAL store with no granted capability and pins the resolved version,
# digest and rendered argv(s) into the step; the step loop re-resolves the pin and
# refuses any drift (``recipe_digest_changed``) before anything runs. Every argv
# still passes ``validate_argv`` and runs through ``_run_step`` in the job tree, so
# a reference never widens what a step may execute. Each run writes its recipe
# receipt; a pipeline runs fail-fast and binds one combined receipt.

MAX_RECIPE_STEP_PARAMS = recipe_runner.MAX_REF_PARAMS


def _recipe_refused(name: str, exc: BaseException) -> HostJobError:
    reason = getattr(exc, "reason", type(exc).__name__)
    return HostJobError(f"host_job_recipe_refused:{name}:{reason}:{exc}"[:300])


def _resolve_recipe(
    root: Path, name: str, ref: str, params: Mapping[str, Any] | None
) -> tuple[recipe_runner.ResolvedRecipeRef, list[list[str]]]:
    try:
        resolved = recipe_runner.resolve_recipe_ref(root, ref, params=params)
    except (tool_recipes.RecipeErrorBase, OSError, ValueError) as exc:
        raise _recipe_refused(name, exc) from exc
    return resolved, [validate_argv(list(item.argv), step=name) for item in resolved.steps]


def _recipe_step(raw: Mapping[str, Any], name: str, repo_root: object) -> dict[str, Any]:
    """Resolve and pin one step's recipe reference (refused when it cannot resolve)."""
    if repo_root is None:
        raise HostJobError(f"host_job_recipe_refused:{name}:no_repository")
    text = raw.get("recipe")
    if not isinstance(text, str) or not text.strip():
        raise HostJobError(f"host_job_recipe_refused:{name}:recipe_not_a_string")
    ref = text if recipe_runner.is_recipe_ref(text) else recipe_runner.RECIPE_REF_PREFIX + text
    params = raw.get("params")
    if params is not None and (
        not isinstance(params, Mapping) or len(params) > MAX_RECIPE_STEP_PARAMS
    ):
        raise HostJobError(f"host_job_recipe_refused:{name}:params_invalid")
    typed = None if not params else {str(key): value for key, value in params.items()}
    resolved, argvs = _resolve_recipe(Path(str(repo_root)), name, ref, typed)
    pin: dict[str, Any] = {
        "ref": resolved.pinned(),
        "kind": resolved.kind,
        "recipe_id": resolved.recipe_id,
        "version": resolved.version,
        "digest": resolved.resolved_digest,
        "argvs": argvs,
    }
    if typed:
        pin["params"] = typed
    return pin


def _run_recipe_step(
    step: Mapping[str, Any], tree: Path, log_path: Path, record: dict[str, Any], path: Path,
    role: str, root: Path,
) -> dict[str, Any]:
    """Re-resolve the pin, then run its argv(s) fail-fast, one receipt per run."""
    pin = step["recipe"]
    name = str(step["name"])
    resolved, argvs = _resolve_recipe(root, name, str(pin["ref"]), pin.get("params") or None)
    if resolved.resolved_digest != pin.get("digest") or argvs != pin.get("argvs"):
        raise HostJobError(
            f"host_job_recipe_refused:{name}:{recipe_runner.REASON_RECIPE_DIGEST_CHANGED}"
        )
    receipts: list[tool_recipes.InvocationReceipt | None] = []
    sub_rows: list[dict[str, Any]] = []
    row: dict[str, Any] = {"recipe": dict(pin)}
    for index, (validated, argv) in enumerate(zip(resolved.steps, argvs)):
        started_wall, started = _utcnow_iso(), time.monotonic()
        if argv[0] == "python":
            # The repository's interpreter, as in a direct recipe run: PATH may hold another or none.
            argv = [str(recipe_runner.resolve_executable(root, argv[0])), *argv[1:]]
        sub = _run_step(step, tree, log_path, record, path, role, argv=argv, append=index > 0)
        spawned = not sub.get("spawn_error")
        receipt, persisted, error = recipe_runner.record_receipt(
            root, validated,
            exit_status=(tool_recipes.EXIT_STATUS_COMPLETED if spawned
                         else tool_recipes.EXIT_STATUS_SPAWN_FAILED),
            returncode=sub.get("rc") if spawned else None,
            started_at=started_wall, finished_at=_utcnow_iso(),
            duration_seconds=round(time.monotonic() - started, 3),
        )
        receipts.append(receipt)
        entry: dict[str, Any] = {"index": index, "recipe_id": validated.recipe.id,
                                 "argv": sub.get("argv"), "rc": sub.get("rc"),
                                 "receipt_digest": receipt.digest, "receipt_persisted": persisted}
        if sub.get("spawn_error"):
            entry["spawn_error"] = sub["spawn_error"]
        if error:
            entry["receipt_error"] = error
        sub_rows.append(entry)
        row.update(sub)  # the row reports the last argv that ran, as a plain run step does
        if sub.get("rc") != 0:
            break
    if resolved.kind == recipe_runner.REF_KIND_PIPELINE:
        payload, persisted, error = recipe_runner.record_pipeline_receipt(root, resolved, receipts)
        outcome: dict[str, Any] = {
            "kind": resolved.kind, "status": payload["status"],
            "failed_step": payload["failed_step"],
            "skipped_steps": len(resolved.steps) - len(sub_rows),
            "receipt_digest": payload["digest"], "receipt_persisted": persisted,
        }
        if error:
            outcome["receipt_error"] = error
        row["recipe_steps"] = sub_rows
    else:
        only = sub_rows[0]
        outcome = {"kind": resolved.kind, "status": "completed" if only["rc"] == 0 else "failed",
                   "receipt_digest": only["receipt_digest"],
                   "receipt_persisted": only["receipt_persisted"]}
        if only.get("receipt_error"):
            outcome["receipt_error"] = only["receipt_error"]
    row["recipe_receipt"] = outcome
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
    if record.get("failure_reason") == hub_resource_queue.RESOURCE_EXHAUSTED:
        # NF-2026-01003: the host killed the step, so nothing failed validation.
        transition = CALLBACK_TRANSITIONS[STATE_LOST]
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
    if "failure_reason" in record:
        record["callback_result"]["failure_reason"] = record["failure_reason"]
    _write(path, record)
    _write(path.with_name(RECEIPT_FILE), _receipt(record))
    if isinstance(record.get("candidate"), Mapping):
        # After the receipt, so the evidence binds the receipt's own bytes.
        _attach_candidate_evidence(record, path)
        _write(path, record)
    return record


def _receipt(record: Mapping[str, Any]) -> dict[str, Any]:
    keep = ("name", "kind", "attempt", "role", "rc", "started_at", "finished_at",
            "wall_seconds", "log_head", "log_tail", "log_truncated", "log_path",
            "value", "next", "promoted", "error", "spawn_error",
            # NF-2026-02907: a recipe step's pin, its receipt(s) and per-step outcome.
            "recipe", "recipe_receipt", "recipe_steps",
            *hub_resource_queue.CLASSIFICATION_KEYS)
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
        **{key: record[key] for key in ("failure_reason", "artifact_mounts", "candidate", "gate",
                                        "candidate_outputs") if key in record},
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
            if isinstance(step.get("recipe"), Mapping):  # NF-2026-02907: a pinned recipe step
                row.update(_run_recipe_step(step, tree, log_path, record, path, role, root))
            else:
                row.update(_run_step(step, tree, log_path, record, path, role))
            row.update(hub_resource_queue.sigkill_classification(row.get("rc")))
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
    declared = record.get("resources")
    try:
        with hub_resource_queue.held(
            Path(str(record["db_path"])),
            hub_resource_queue.CPU_HEAVY,
            f"host_job:{record['job_id']}",
            max_wait_seconds=record.get("resource_wait_seconds", 1),  # 0 means no deadline
            **({} if declared is None else {"resources": declared}),
        ) as lease:
            record.update(lease=lease.as_record(), state=STATE_RUNNING,
                          started_at=_utcnow_iso())
            _write(path, record)
            if record.get("artifacts"):
                # Here, not in ``start``: hashing gigabytes must not hold the caller.
                # Every attempt verifies again, so a resume never trusts an old mount.
                record["artifact_mounts"] = _mount_artifacts(root, tree, record["artifacts"])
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
                current = _next_after(steps, index, row, on_fail)
            if failed is not None:
                record["failed_step"] = failed.get("name")
                if failed.get("failure_class"):  # NF-2026-01003: infra, not the step's own verdict
                    record["failure_reason"] = failed["failure_class"]
                if on_fail and on_fail != failed.get("name"):
                    _execute(steps[by_name[on_fail]], record, path, root, tree, "on_fail")
            record["state"] = STATE_FAILED if failed is not None else STATE_COMPLETED
            if failed is None and isinstance(record.get("candidate"), Mapping):
                try:  # NF-2026-01018: green only on the measured candidate bytes
                    _settle_candidate(record, root, tree)
                except HostJobError as exc:
                    record.update(state=STATE_FAILED, error=str(exc)[:300])
    except Exception as exc:  # noqa: BLE001 - any failure must reach the record
        record["state"] = STATE_FAILED
        record["error"] = f"{type(exc).__name__}:{exc}"[:300]
        if isinstance(exc, hub_resource_queue.ResourceWaitTimeout):
            record["failure_reason"] = hub_resource_queue.WAIT_TIMEOUT_REASON
    return _finish(record, path)


# --- status / cancel ---------------------------------------------------------------


def _launcher_record(root: Path, job_id: str) -> Mapping[str, Any]:
    try:
        loaded = recipe_runner._load_status(job_dir(root, job_id) / LAUNCHER_FILE)
    except OSError:  # unreadable reads as absent, as _load_status already treats PermissionError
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


def _recorded_process_alive(pid: int, recorded_ticks: object) -> bool:
    """Alive unless ``pid`` is proven dead or proven recycled.

    After a reboot an unrelated process can own the dead runner's PID; only the
    creation time recorded at spawn tells them apart. Anything unproven is alive.
    """
    if not platform_io.process_is_alive(pid):
        return False
    if not isinstance(recorded_ticks, int) or isinstance(recorded_ticks, bool):
        return True
    from . import process_identity

    evidence = process_identity._pid_identity_evidence(pid, recorded_ticks)
    return evidence.verdict is not process_identity.PidIdentityVerdict.MISMATCH


def _launch_overdue(record: Mapping[str, Any]) -> bool:
    """Queued longer than any launch takes; an unreadable time proves nothing, so False."""
    # A resumed job keeps its first queued_at, so only resumed_at dates this launch.
    stamp = record.get("resumed_at") or record.get("queued_at")
    try:
        age = datetime.now(timezone.utc) - datetime.fromisoformat(str(stamp))
    except (TypeError, ValueError):
        return False
    return age.total_seconds() > QUEUED_LAUNCH_SECONDS


def _observed_state(root: Path, record: Mapping[str, Any]) -> str:
    """The recorded state, or ``lost`` when no process that could advance it is alive."""
    state = str(record.get("state") or "")
    if state in TERMINAL_STATES:
        return state
    job_id = str(record["job_id"])
    runners = [(_pid(record.get("pid")), record.get("pid_start_ticks")),
               (_launcher_pid(root, job_id), _launcher_ticks(root, job_id))]
    known = [(pid, ticks) for pid, ticks in runners if pid is not None]
    if known:
        alive = any(_recorded_process_alive(pid, ticks) for pid, ticks in known)
        return state if alive else STATE_LOST
    # No runner was ever recorded: the server died between queueing the job and
    # launching its child, so nothing will ever advance it.
    if state == STATE_QUEUED and _launch_overdue(record):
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
    with _job_lock(root, job_id):  # no resume may spawn a new child behind these kills
        return _cancel_locked(root, job_id)


def _cancel_locked(root: Path, job_id: str) -> dict[str, Any]:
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


# --- list / restart reconcile ----------------------------------------------------------


def _job_records(root: Path) -> list[tuple[float, str]]:
    """``(record mtime, job_id)`` newest first; a directory without a record is not a job."""
    found: list[tuple[float, str]] = []
    try:
        names = os.listdir(root.joinpath(*HOST_JOBS_REL))
    except FileNotFoundError:
        return []
    for name in names:
        if not _JOB_ID_RE.fullmatch(name):
            continue
        try:
            found.append((record_path(root, name).stat().st_mtime, name))
        except OSError:  # one unreadable record must not hide every other job
            continue
    return sorted(found, reverse=True)


def _list_row(root: Path, job_id: str, mtime: float) -> dict[str, Any]:
    row: dict[str, Any] = {
        "job_id": job_id, "state": None, "step": None, "queued_at": None, "started_at": None,
        "finished_at": None, "updated_at": datetime.fromtimestamp(mtime, timezone.utc).isoformat(),
        "owner_task_id": None, "resumable": False, "needs_manual_resume": None,
    }
    try:
        record = recipe_runner._load_status(record_path(root, job_id))
    except OSError:
        record = None
    if record is None:  # named, never dropped: a hidden job would read as no job
        row["error"] = "host_job_record_unreadable"
        return row
    state = _observed_state(root, {**record, "job_id": job_id})
    current, rows, binding = record.get("current_step"), record.get("rows"), record.get("callback")
    if isinstance(current, Mapping):
        row["step"] = current.get("name")
    elif rows:
        row["step"] = rows[-1].get("name")
    if isinstance(binding, Mapping):
        row["owner_task_id"] = binding.get("task_id")
    for key in ("queued_at", "started_at", "finished_at", "needs_manual_resume"):
        row[key] = record.get(key)
    row.update(state=state, resumable=_resume_block(state, record) is None)
    return row


def list_jobs(repo_root: str | os.PathLike[str], limit: int = DEFAULT_LIST_JOBS) -> dict[str, Any]:
    """The newest ``limit`` jobs as one bounded row each; reads only, writes nothing."""
    if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1:
        raise HostJobError(f"host_job_list_limit_invalid:{limit!r}"[:80])
    root = Path(repo_root).resolve()
    found = _job_records(root)
    shown = found[: min(limit, MAX_LIST_JOBS)]
    return {"ok": True, "schema_id": SCHEMA_ID, "total": len(found),
            "truncated": len(found) > len(shown),
            "jobs": [_list_row(root, job_id, mtime) for mtime, job_id in shown]}


def _first_unfinished_step(record: Mapping[str, Any]) -> str:
    """Replay the current attempt's rows over the step graph; ``$end`` when all finished.

    Only an rc 0 row finishes a step, so a step whose row failed is itself the
    first unfinished one. Rows the graph cannot explain, or an on_fail step that
    already ran (it may have rolled the tree back), are refused, never guessed.
    """
    steps = list(record.get("steps") or [])
    by_name = {str(step["name"]): index for index, step in enumerate(steps)}
    current = str(record.get("start_step"))
    for row in record.get("rows") or []:
        if row.get("attempt") != record.get("attempt"):
            continue
        if row.get("role") == "on_fail":
            raise HostJobError("host_job_on_fail_already_ran")
        if row.get("name") != current or current not in by_name:
            raise HostJobError("host_job_rows_do_not_match_steps")
        if row.get("rc") == 0:
            current = _next_after(steps, by_name[current], row, record.get("on_fail"))
    return current


def _awaits_reconcile(root: Path, record: Mapping[str, Any]) -> bool:
    return not record.get("needs_manual_resume") and _observed_state(root, record) == STATE_LOST


def _on_fail_interrupted(record: Mapping[str, Any]) -> bool:
    """The runner died inside on_fail, so the tree may be half rolled back."""
    current = record.get("current_step")
    if not isinstance(current, Mapping):
        return False
    if current.get("role"):
        return current["role"] == "on_fail"
    # A record written before the role was stored names only the step.
    return current.get("name") is not None and current.get("name") == record.get("on_fail")


def _reconcile_job(root: Path, job_id: str) -> dict[str, Any] | None:
    """Resume, finish or mark one lost job; ``None`` when there is nothing to do."""
    if not _awaits_reconcile(root, _load(root, job_id)):
        return None
    with _job_lock(root, job_id):
        # A cancel, a manual resume or the runner's own last write may have landed since
        # that read. Everything below is decided from this one: the runner is dead and
        # the lock keeps every other writer out, so it cannot go stale.
        record = _load(root, job_id)
        if not _awaits_reconcile(root, record):
            return None
        return _reconcile_locked(root, job_id, record)


def _reconcile_locked(root: Path, job_id: str, record: dict[str, Any]) -> dict[str, Any]:
    path = record_path(root, job_id)
    # The runner died but its step may live on: a second copy must not share the tree.
    # Not marked, because the step ends by itself and the next start can then resume.
    current = record.get("current_step")
    step_pid = _pid(current.get("pid")) if isinstance(current, Mapping) else None
    if step_pid is not None and _recorded_process_alive(step_pid, current.get("start_ticks")):
        return {"job_id": job_id, "outcome": "skipped", "reason": "host_job_step_still_running"}
    step = ""
    stored = record.get("checkpoint_digest")
    if not stored:
        reason = "host_job_checkpoint_digest_missing"
    elif stored != _checkpoint_digest(record):
        reason = "host_job_checkpoint_digest_mismatch"
    elif _on_fail_interrupted(record):
        reason = "host_job_on_fail_interrupted"
    else:
        reason = _resume_block(STATE_LOST, record) or ""
        if not reason:
            try:
                step = _first_unfinished_step(record)
            except HostJobError as exc:
                reason = exc.reason
    if reason:
        record["needs_manual_resume"] = reason
        _write(path, record)
        return {"job_id": job_id, "outcome": "needs_manual_resume", "reason": reason}
    if step == END:
        # Every step has its rc 0 row; only the receipt and callback were lost. The
        # attempt is unchanged, so the outbox drops a callback it already holds.
        record.pop("current_step", None)
        record["state"] = STATE_COMPLETED
        _finish(record, path)
        return {"job_id": job_id, "outcome": "finished"}
    _resume(root, job_id, step, spawn=True)
    return {"job_id": job_id, "outcome": "resumed", "step": step}


def reconcile_after_restart(repo_root: str | os.PathLike[str]) -> dict[str, Any]:
    """Resume every job whose runner died (crash, power cut) from its first unfinished step.

    Every MCP client has its own server process, so one non-blocking
    cross-process lock keeps two of them from spawning the same job twice; the
    loser leaves the pass to the holder. The loop is sequential on purpose:
    jobs are few, and a resumed one only spawns a child that queues for cpu_heavy.
    """
    root = Path(repo_root).resolve()
    reply: dict[str, Any] = {"ok": True, "schema_id": SCHEMA_ID, "jobs": []}
    if not _job_records(root):
        return reply
    lock = platform_io.open_lock_file(root.joinpath(*HOST_JOBS_REL, RECONCILE_LOCK_FILE))
    try:
        try:
            platform_io.lock_fd(lock, blocking=False)
        except OSError:
            return {**reply, "coalesced": True, "reason": "host_job_reconcile_owner_active"}
        try:
            for _mtime, job_id in reversed(_job_records(root)):  # oldest first: FIFO lease order
                try:
                    outcome = _reconcile_job(root, job_id)
                except Exception as exc:  # noqa: BLE001 - named; one bad record never stops the rest
                    outcome = {"job_id": job_id, "outcome": "error",
                               "reason": f"{type(exc).__name__}:{exc}"[:240]}
                if outcome is not None:
                    reply["jobs"].append(outcome)
        finally:
            platform_io.unlock_fd(lock)
    finally:
        os.close(lock)
    return reply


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


DETAIL_BRIEF = "brief"
DETAIL_FULL = "full"
DETAIL_VALUES: frozenset[str] = frozenset({DETAIL_BRIEF, DETAIL_FULL})
_LOG_HASH_CHUNK = 1024 * 1024
_BRIEF_TOP_KEYS = (
    "ok", "schema_id", "job_id", "state", "repository", "requested_commit", "pinned_commit",
    "tree", "on_fail", "start_step", "attempt", "failed_step", "error", "failure_reason", "verdict",
    "changed_files", "changed_files_error", "callback_result", "cancelled_step", "resources",
    "queued_at", "started_at", "resumed_at", "cancelled_at", "finished_at", "tree_discarded_at",
    "record_path", "receipt_path", "artifact_mounts",
    "gate", "candidate", "outputs", "candidate_outputs", "candidate_evidence",
)
_BRIEF_CURRENT_STEP_KEYS = ("name", "pid", "started_at")
_BRIEF_ROW_KEYS = (
    "name", "kind", "attempt", "role", "rc", "started_at", "finished_at", "wall_seconds",
    "value", "next", "promoted", "error", "spawn_error", "log_path",
    *hub_resource_queue.CLASSIFICATION_KEYS,
)


def _log_digest(row: Mapping[str, Any]) -> dict[str, Any] | None:
    """``{bytes, sha256}`` of the row's step log, streamed; sha256 is None when unreadable."""
    log_path, recorded = row.get("log_path"), row.get("log_bytes")
    if not log_path and recorded is None:
        return None
    fallback = recorded if isinstance(recorded, int) and not isinstance(recorded, bool) else 0
    digest, size = hashlib.sha256(), 0
    try:
        with open(str(log_path), "rb") as handle:
            while chunk := handle.read(_LOG_HASH_CHUNK):
                digest.update(chunk)
                size += len(chunk)
    except (OSError, ValueError):
        return {"bytes": fallback, "sha256": None}
    return {"bytes": size, "sha256": digest.hexdigest()}


def brief_record(record: Mapping[str, Any]) -> dict[str, Any]:
    """The poll projection of a status payload: no log excerpts, no step spec/argv."""
    brief = {key: record[key] for key in _BRIEF_TOP_KEYS if key in record}
    current = record.get("current_step")
    if isinstance(current, Mapping):
        brief["current_step"] = {k: current[k] for k in _BRIEF_CURRENT_STEP_KEYS if k in current}
    rows: list[dict[str, Any]] = []
    for row in record.get("rows") or []:
        item = {key: row[key] for key in _BRIEF_ROW_KEYS if key in row}
        item["log"] = _log_digest(row)  # None when the step wrote no log (decide, promote)
        rows.append(item)
    brief["rows"] = rows
    return brief


def status_reply(
    repo_root: str | os.PathLike[str], job_id: str, wait_seconds: float = 0, detail: str = DETAIL_BRIEF
) -> dict[str, Any]:
    if detail not in DETAIL_VALUES:
        return _refusal(HostJobError(f"host_job_detail_invalid:{str(detail)[:40]}"))
    try:
        payload = status(repo_root, job_id, wait_seconds=wait_seconds)
    except (HostJobError, OSError) as exc:
        return _refusal(exc)
    return payload if detail == DETAIL_FULL else brief_record(payload)


def cancel_reply(repo_root: str | os.PathLike[str], job_id: str) -> dict[str, Any]:
    try:
        return cancel(repo_root, job_id)
    except (HostJobError, hub_resource_queue.ResourceQueueError, OSError) as exc:
        return _refusal(exc)


def list_reply(repo_root: str | os.PathLike[str], limit: int = DEFAULT_LIST_JOBS) -> dict[str, Any]:
    try:
        return list_jobs(repo_root, limit=limit)
    except (HostJobError, OSError) as exc:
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
    "HOST_CHECK_FAILED",
    "HOST_CHECK_PENDING",
    "HOST_JOBS_REL",
    "HOST_JOB_EVIDENCE_EVENT",
    "HostJobError",
    "attach_host_job_evidence",
    "gate_refusal",
    "gate_registered",
    "host_check_refusal",
    "review_candidate_identity",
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
    "list_jobs",
    "list_reply",
    "parse_spec",
    "receipt_path",
    "reconcile_after_restart",
    "record_path",
    "resolve_commit",
    "run_job",
    "start",
    "start_reply",
    "status",
    "status_reply",
    "validate_argv",
]
