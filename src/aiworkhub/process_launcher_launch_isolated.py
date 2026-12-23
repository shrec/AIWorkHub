"""One isolated worker launch, extracted from ``ProcessManager``.

``ProcessManager._launch_isolated`` is a thin delegation to
:func:`launch_isolated` below.  The move is byte-for-byte apart from the
four-space dedent a method-to-function move forces and eight annotations named
in ``LAUNCH_ISOLATED_ANNOTATION_ALIASES``; ``self`` is still the
:class:`ProcessManager` instance, so every ``self.`` collaborator resolves
exactly as before.  Module level collaborators are re-bound from the
``process_launcher`` module object on entry rather than imported here, because
the test suite monkeypatches that module and a name captured at import time
would leave those patches pointing at code this function no longer calls --
silently, with the tests still green.
"""

from __future__ import annotations

import time
from typing import TYPE_CHECKING, Any, Callable

if TYPE_CHECKING:  # names used only in annotations, which are never evaluated
    from pathlib import Path as _PathT

    from .vscode_lm_bridge import BridgeRequest as _BridgeRequestT
    from .worker_workspace import WorkerWorkspace as _WorkerWorkspaceT

__all__ = [
    "all_relaunch_input_paths",
    "bind_review_contract",
    "launch_isolated",
    "register_relaunched_worker",
    "relaunch_fresh_after_missing_transcript",
    "relaunch_input_paths",
    "spawn_relaunched_supervisor",
    "spawn_with_stdin_payload",
]

# Eight local-variable annotations in the moved body named ``Path``,
# ``WorkerWorkspace`` and ``vscode_lm_bridge`` -- module-level imports in
# ``process_launcher`` that the seam preamble below turns into function locals.
# A variable is not valid as a type, so each was re-pointed at the alias above.
# ``from __future__ import annotations`` leaves annotations as strings and a
# local variable annotation is never evaluated at runtime either way, so this is
# a type-checker-only change with no runtime effect whatsoever.
LAUNCH_ISOLATED_ANNOTATION_ALIASES: tuple[str, ...] = (
    "_BridgeRequestT",
    "_PathT",
    "_WorkerWorkspaceT",
)

# NF-2026-01184: a provider that dies within ~1 s of spawn (e.g. a 403
# oauth_not_allowed_for_organization) used to be reported as 'running'.  After
# spawn the launch reply waits at most this many seconds for the child; 0
# disables the probe and restores the old immediate 'running' reply.  Read at
# call time (never bound as a default) so tests can monkeypatch it.
LAUNCH_EARLY_EXIT_PROBE_SECONDS: float = 3.0
LAUNCH_EARLY_EXIT_POLL_SECONDS: float = 0.1
LAUNCH_EARLY_EXIT_STATUS_HINT = (
    "the launched process exited during the launch probe; agent_task_status "
    "holds the classified terminal failure for this request"
)
# Bounded subset of the finalizer's terminal event surfaced in the reply; the
# full event stays in the request log, which agent_task_status reads.
_EARLY_EXIT_TERMINAL_EVENT_KEYS: tuple[str, ...] = (
    "state",
    "exit_code",
    "returncode",
    "error",
    "reason",
    "substatus",
    "failure_class",
    "failure_kind",
    "terminal_failure",
    "provider_failure",
)


def _persist_rework_conflicts_or_reject(
    repo: Any,
    task_id: str,
    request_id: str,
    runner: str,
    rework_conflicts: list[dict[str, Any]],
) -> str:
    """Write a rework launch's base-drift conflicts to durable task state.

    NF-2026-02723: ``terminal_retry_rework_carry`` re-derives the conflicts
    only from this task event, so a failed write refuses the launch pre-claim
    with ``LaunchRejected("rework_base_drift_conflicts_persist_failed:<reason>")``
    instead of starting a worker whose conflicts a later retry would lose.
    Collaborators resolve on the ``process_launcher`` module (see the module
    docstring).  Returns the store's named outcome for the launch metadata.
    """
    from . import process_launcher as _pl

    recorded, reason = _pl.task_store.record_rework_base_drift_conflicts(
        repo, task_id, request_id, runner, rework_conflicts
    )
    if not recorded:
        raise _pl.LaunchRejected(
            f"rework_base_drift_conflicts_persist_failed:{str(reason)[:300]}"
        )
    return str(reason)


def probe_launch_early_exit(
    manager: Any,
    request_id: str,
    process: Any,
    monitor: Any,
    reply: dict[str, Any],
) -> dict[str, Any]:
    """Return ``reply``, or a non-'running' copy when the child already exited.

    Waits on the already started monitor thread -- which runs the existing
    finalizer -- for at most ``LAUNCH_EARLY_EXIT_PROBE_SECONDS``.  It never
    kills the child and never finalizes on its own: when the monitor finished
    in time the finalizer's own terminal event supplies the state, otherwise
    the reply says 'exited' with the exit code and points at agent_task_status.
    """

    window = float(LAUNCH_EARLY_EXIT_PROBE_SECONDS)
    if window <= 0:
        return reply
    probed = dict(reply)
    try:
        deadline = time.monotonic() + window
        while monitor.is_alive():
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            monitor.join(min(LAUNCH_EARLY_EXIT_POLL_SECONDS, remaining))
        exit_code = process.poll()
        if exit_code is None:
            return reply
        # Once an exit is observed it is never undone: a later error keeps 'exited'.
        probed["state"] = "exited"
        probed["exit_code"] = exit_code
        probed["early_exit_probe_seconds"] = window
        probed["status_hint"] = LAUNCH_EARLY_EXIT_STATUS_HINT
        if monitor.is_alive():
            return probed
        events = manager._request_events(request_id)
        latest = events[-1] if events else None
        state = latest.get("state") if isinstance(latest, dict) else None
        if isinstance(state, str) and state and state != "running":
            probed["state"] = state
            probed["terminal_event"] = {
                key: latest[key]
                for key in _EARLY_EXIT_TERMINAL_EVENT_KEYS
                if key in latest
            }
        return probed
    except Exception as exc:  # noqa: BLE001 - the child is live and monitored
        probed["early_exit_probe_error"] = f"{type(exc).__name__}: {exc}"[:300]
        return probed

# The seams are runtime names only.  ``Any`` and ``Callable`` appear solely in
# annotations -- which are never evaluated -- so they are resolved from this
# module's own imports and are deliberately NOT re-bound below.  A name that is
# never evaluated cannot carry a monkeypatch, and shadowing it here would only
# hide it from the type checker.
LAUNCH_ISOLATED_SEAM_NAMES: tuple[str, ...] = (
    "LAUNCH_IMPLEMENTED",
    "LaunchRejected",
    "MAX_WORKER_STREAM_LOG_BYTES",
    "Mapping",
    "Path",
    "VSCODE_LM_IN_PROCESS_BACKEND",
    "WorkerWorkspace",
    "WorkspaceError",
    "_LiveProcess",
    "_ReviewerReservationTerminalized",
    "_VSCODE_LM_IN_PROCESS_ADAPTERS",
    "_appcontainer_supervisor_env",
    "_appcontainer_supervisor_identity",
    "_bounded_launch_diagnostic",
    "_committed_claim_card",
    "_enforce_quality_review_launch_binding",
    "_external_readonly_dirs",
    "_launch_project_context",
    "_launch_source_graph_request",
    "_legacy_timeout_fields",
    "_materialize_crash_retry_packet",
    "_materialize_worker_rework_overlay",
    "_memory_launch_admission",
    "_parse_card",
    "_path_manifest",
    "_persist_rework_conflicts_or_reject",
    "_pid_start_ticks",
    "_project_context_delivery",
    "_provision_worker_mcp_runtime_for_authority",
    "_release_launch_request_resources",
    "_sandbox_backend_for_adapter",
    "_task_authority_repo",
    "_terminate_process_group",
    "_toolchain_authority",
    "_touch_0600",
    "_utcnow",
    "_validate_adapter_identity",
    "_validation_only_replay_authorization",
    "_vscode_lm_worker_env",
    "_worker_launch_cwd",
    "_worker_mcp_session_topic",
    "_worker_mcp_source_graph_targets",
    "_worker_supervisor_script",
    "_write_terminal_authority_grant",
    "build_residual_contract_manifest",
    "build_worker_prompt",
    "chmod_path",
    "cleanup_workspace",
    "core",
    "create_quality_review_workspace",
    "create_workspace",
    "exception_text_with_site",
    "finalize_superseded_reviewer",
    "hashlib",
    "json",
    "kilo_auth",
    "launch_admission",
    "launch_gates_open",
    "launch_release_failures",
    "make_request_dir",
    "nullcontext",
    "os",
    "preparation_stall_seconds",
    "process_group_launch_kwargs",
    "project_context",
    "provision_opencode_worker_config",
    "quality_review",
    "recheck_reviewer_target",
    "record_pre_provider_launch_failure",
    "relaunch_input_paths",
    "reviewer_prewarm_capacity",
    "reviewer_prewarm_refusal",
    "rework_conflicts_for_launch",
    "runtime_adapters",
    "sandbox_argv",
    "spawn_with_stdin_payload",
    "subprocess",
    "superseded_reviewer_result",
    "sys",
    "task_engine",
    "threading",
    "unlink_if_regular",
    "uuid",
    "validate_workforce_identity",
    "vscode_lm_bridge",
    "worker_ai_tools_mcp",
    "worker_launch_env",
    "write_json_0600",
)

# Names declared above that are genuinely new to this module rather than
# re-bound from ``process_launcher``: ``_appcontainer_supervisor_identity`` is
# defined below and is a free variable of ``launch_isolated`` like every other
# seam, but it has no counterpart on ``process_launcher`` to read at call time
# and it is expected to already be an attribute of this module -- both things
# that would be drift for every other seam in ``LAUNCH_ISOLATED_SEAM_NAMES``.
# The two NF-2026-01354 helpers are the same kind: ``ProcessManager`` imports
# them from here for the Claude auth relaunch and the direct launch path, and
# so are the three superseded-reviewer helpers defined in this module, and
# ``_persist_rework_conflicts_or_reject`` (NF-2026-02723).
LAUNCH_ISOLATED_LOCAL_SEAM_NAMES: tuple[str, ...] = (
    "_appcontainer_supervisor_identity",
    "_persist_rework_conflicts_or_reject",
    "finalize_superseded_reviewer",
    "launch_release_failures",
    "recheck_reviewer_target",
    "relaunch_input_paths",
    "reviewer_prewarm_refusal",
    "spawn_with_stdin_payload",
    "superseded_reviewer_result",
)


def _appcontainer_supervisor_identity(
    *, repo_id: str, worker_kind: str, platform: str
) -> dict[str, str]:
    """Shape the AppContainer identity fields carried into the supervisor spec.

    Only the ``win32`` path adds ``backend`` and normalizes ``worker_kind``;
    every other platform passes both values through unchanged so editor-hosted
    and non-Windows behaviour is untouched.
    """
    if platform != "win32":
        return {"repo_id": repo_id, "worker_kind": worker_kind}
    if not repo_id:
        raise ValueError("repo_id must be a non-empty string for windows_appcontainer")
    normalized_kind = "_".join(worker_kind.lower().replace("-", "").split())
    if not normalized_kind:
        raise ValueError("worker_kind must be a non-empty string for windows_appcontainer")
    return {
        "backend": "windows_appcontainer",
        "repo_id": repo_id,
        "worker_kind": normalized_kind,
    }


def relaunch_input_paths(process_dir: _PathT, request_id: str) -> tuple[_PathT, _PathT]:
    """The exact prompt bytes and supervisor spec one Claude auth relaunch replays.

    NF-2026-01354: the relaunch rebuilt its spec by hand, dropped the prompt
    byte count, the AppContainer identity and the worker MCP bridge, and fed
    the supervisor ``DEVNULL``.  Replaying the first launch's own spec and
    stdin bytes leaves nothing for the two launches to disagree about.
    """
    return (
        process_dir / f"{request_id}.prompt",
        process_dir / f"{request_id}.relaunch-spec.json",
    )


def all_relaunch_input_paths(process_dir: _PathT, request_id: str) -> tuple[_PathT, ...]:
    """Every file a relaunch keeps for one request: the auth-replay pair plus the
    NF-2026-02671 full prompt a fresh relaunch needs.  The finalizer removes all
    of them once no relaunch can follow."""
    from . import rework_session_resume as _rsr

    return (
        *relaunch_input_paths(process_dir, request_id),
        _rsr.fresh_prompt_path(process_dir, request_id),
    )


def spawn_relaunched_supervisor(
    manager: Any,
    *,
    request_id: str,
    metadata: dict[str, Any],
    workspace: Any,
    worker_argv: list[str],
    worker_cwd: str,
    status_path: Any,
    spec_path: Any,
    stdin_payload: bytes,
    relaunch_spec: dict[str, Any],
    rejected_token_evidence: Any,
) -> tuple[Any, int | None, str]:
    """Spawn the supervisor for a relaunch: ``(process, start_ticks, refusal)``.

    ``refusal`` is empty on success.  Shared by the Claude auth relaunch and
    the NF-2026-02671 fresh relaunch so both build the same child.  Collaborators
    are read from ``process_launcher`` at call time (see the module docstring).
    """
    from . import process_launcher as _pl

    runtime_adapters = _pl.runtime_adapters
    worker_launch_env = _pl.worker_launch_env
    _pl.write_json_0600(spec_path, relaunch_spec)
    # Same environment rules as the first launch (launch_isolated):
    # an AppContainer child needs its HOME-local TEMP and LOCALAPPDATA.
    sandbox_backend = metadata.get("sandbox_backend")
    launch_env = worker_launch_env(
        "claude_cli",
        repo=manager.repo,
        request_id=request_id,
        home=(
            workspace.home
            if sandbox_backend
            in {"landlock", "windows_appcontainer", _pl.VSCODE_LM_IN_PROCESS_BACKEND}
            else None
        ),
        isolated_task_queue_db=True,
        sandbox_backend=sandbox_backend,
        advisor_plan=runtime_adapters.claude_advisor_replay(worker_argv),
    )
    if sandbox_backend == "windows_appcontainer":
        _pl.windows_appcontainer.supervisor_appdata_env(launch_env)
    if rejected_token_evidence is not None:
        _pl.claude_auth.drop_rejected_env_token(launch_env, rejected_token_evidence)
    try:
        process = _pl._spawn_with_stdin_payload(
            manager._popen,
            [_pl.sys.executable, str(_pl._worker_supervisor_script()), "--spec", str(spec_path)],
            stdin_payload=stdin_payload,
            detach_status_path=status_path,  # NF-2026-02484
            cwd=worker_cwd,
            env=launch_env,
            stdout=_pl.subprocess.DEVNULL,
            stderr=_pl.subprocess.DEVNULL,
            shell=False,
            **_pl.process_group_launch_kwargs(_pl.os.name),
        )
    except (_pl.LaunchRejected, OSError) as exc:
        _pl.unlink_if_regular(spec_path)
        return None, None, (
            str(exc)[:500]
            if isinstance(exc, _pl.LaunchRejected)
            else f"supervisor_spawn_failed:{type(exc).__name__}"
        )
    start_ticks = getattr(process, "pid_start_ticks", None)
    if type(start_ticks) is not int:
        start_ticks = _pl._pid_start_ticks(process.pid)
    if start_ticks is None:
        _pl._terminate_process_group(process.pid, grace_seconds=5.0)
        return None, None, "supervisor_pid_identity_unavailable"
    return process, start_ticks, ""


def register_relaunched_worker(
    manager: Any,
    *,
    request_id: str,
    metadata_path: Any,
    metadata: dict[str, Any],
    process: Any,
    start_ticks: int | None,
    status_path: Any,
    stdout_path: Any,
    stderr_path: Any,
    timeout_seconds: int,
    event_extra: Any,
    thread_suffix: str,
) -> dict[str, Any]:
    """Register a relaunched supervisor as the live request and monitor it.

    One definition shared by the Claude auth relaunch and the NF-2026-02671
    fresh relaunch, so neither can drift from the first launch's live row.
    Collaborators are read from ``process_launcher`` at call time.
    """
    from . import process_launcher as _pl

    assert process is not None
    started_at = _pl._utcnow()
    live = _pl._LiveProcess(
        request_id=request_id,
        task_id=str(metadata["task_id"]),
        runner=str(metadata["runner"]),
        topic=str(metadata["topic"]),
        adapter_id="claude_cli",
        model=metadata.get("model"),
        process=process,
        stdout_path=stdout_path,
        stderr_path=stderr_path,
        started_at=started_at,
        timeout_seconds=timeout_seconds,
        isolated=True,
        metadata_path=metadata_path,
        supervisor_status_path=status_path,
        pid_start_ticks=start_ticks,
        claim_epoch=(
            metadata.get("claim_epoch")
            if type(metadata.get("claim_epoch")) is int
            else None
        ),
    )
    with manager._lock:
        manager._live[request_id] = live
    event = manager._append_event({
        "request_id": request_id,
        "task_id": metadata.get("task_id"),
        "runner": metadata.get("runner"),
        "topic": metadata.get("topic"),
        "adapter_id": "claude_cli",
        "model": metadata.get("model"),
        "state": "running",
        "pid": process.pid,
        "pid_start_ticks": start_ticks,
        "started_at": started_at,
        "timeout_seconds": timeout_seconds,
        "stdout_path": str(stdout_path),
        "stderr_path": str(stderr_path),
        "metadata_path": str(metadata_path),
        "supervisor_status_path": str(status_path),
        "prompt_sha256": metadata.get("prompt_sha256"),
        **event_extra,
        "workspace_isolated": True,
        "sandbox_backend": metadata.get("sandbox_backend"),
        "shell": False,
    })
    thread = _pl.threading.Thread(
        target=manager._monitor,
        args=(live,),
        name=f"aiworkhub-task-{request_id[:8]}-{thread_suffix}",
        daemon=True,
    )
    thread.start()
    return event


def relaunch_fresh_after_missing_transcript(
    manager: Any,
    *,
    request_id: str,
    metadata_path: Any,
    metadata: dict[str, Any],
    workspace: Any,
) -> dict[str, Any] | None:
    """NF-2026-02671 backstop: relaunch ONCE fresh when ``--resume`` found nothing.

    A resumed claude run whose logs carry the "No conversation found" exit had
    no session to resume.  The same request is relaunched without the
    ``--resume`` pair and with the full worker prompt parked at launch, and
    ``transcript_missing`` is recorded on the request.  Returns the running
    event (or the supervisor-shaped spawn refusal), or ``None`` whenever any
    precondition is unproven -- the caller then settles ``worker_failed``
    exactly as before.  The persisted count makes a second miss final.
    """
    from . import process_launcher as _pl
    from . import rework_session_resume as _rsr

    resume = metadata.get("rework_session_resume")
    session_id = _rsr.valid_session_id(
        resume.get("resume_session_id")
        if isinstance(resume, dict) and resume.get("resumed") is True
        else None
    )
    if (
        session_id is None
        or str(metadata.get("adapter_id") or "") != "claude_cli"
        or int(metadata.get("fresh_relaunch_count") or 0) != 0
    ):
        return None
    status_path = _pl.Path(str(metadata["supervisor_status_path"]))
    stdout_path = _pl.Path(str(metadata["stdout_path"]))
    stderr_path = _pl.Path(str(metadata["stderr_path"]))
    cancel_path = _pl.Path(str(metadata["cancel_path"]))
    if not _rsr.output_signals_missing_transcript(stdout_path, stderr_path):
        return None
    prompt_path, relaunch_spec_path = relaunch_input_paths(manager.process_dir, request_id)
    try:
        stdin_payload = _rsr.fresh_prompt_path(manager.process_dir, request_id).read_bytes()
        relaunch_spec = _pl.json.loads(relaunch_spec_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    worker_argv = list(metadata["worker_argv"])
    fresh_argv = _rsr.strip_resume_args(worker_argv, session_id)
    if (
        fresh_argv is None
        or not stdin_payload
        or not isinstance(relaunch_spec, dict)
        or relaunch_spec.get("argv") != worker_argv
    ):
        return None
    fresh_spec = {
        **relaunch_spec,
        "argv": fresh_argv,
        _pl.runtime_adapters.WORKER_PROMPT_BYTES_SPEC_KEY: len(stdin_payload),
    }
    # The resumed attempt's logs are the miss's evidence: rotated beside them
    # (0600), never deleted, and under a name the auth retry's own ``attempt1``
    # rotation cannot overwrite.
    rotated: dict[str, str] = {}
    for label, path in (
        ("status", status_path), ("stdout", stdout_path),
        ("stderr", stderr_path), ("cancel", cancel_path),
    ):
        if path.is_file():
            kept = path.with_name(f"{request_id}.resume-miss{path.name[len(request_id):]}")
            _pl.atomic_replace(path, kept)
            _pl.chmod_path(kept, 0o600)
            rotated[label] = str(kept)
    _pl._touch_0600(stdout_path)
    _pl._touch_0600(stderr_path)
    record = _rsr.fresh_fallback_record(session_id)
    # Persisted before anything is spawned (a re-entered finalizer can never
    # relaunch twice), with the argv/prompt identity a later auth retry replays,
    # so it can never resurrect ``--resume``.
    _pl.write_json_0600(metadata_path, {
        **metadata,
        "fresh_relaunch_count": 1,
        "fresh_relaunch": {**record, "attempt1_paths": rotated},
        "rework_session_resume": record,
        "worker_argv": fresh_argv,
        "stdin_payload_sha256": _pl.hashlib.sha256(stdin_payload).hexdigest(),
    })
    _pl.write_json_0600(relaunch_spec_path, fresh_spec)
    _pl._touch_0600(prompt_path)
    prompt_path.write_bytes(stdin_payload)
    manager._append_event({
        "request_id": request_id,
        **{key: metadata.get(key) for key in ("task_id", "runner", "topic", "model")},
        "adapter_id": "claude_cli", "state": "finalizing",
        "provider_process_alive": False, "rework_session_resume": record,
    })
    process, start_ticks, refusal = spawn_relaunched_supervisor(
        manager,
        request_id=request_id,
        metadata=metadata,
        workspace=workspace,
        worker_argv=fresh_argv,
        worker_cwd=str(metadata["worker_cwd"]).strip(),
        status_path=status_path,
        spec_path=manager.process_dir / f"{request_id}.supervisor-spec.json",
        stdin_payload=stdin_payload,
        relaunch_spec=fresh_spec,
        rejected_token_evidence=None,
    )
    if refusal:
        refused = {
            "state": "spawn_failed",
            "exit_code": 126,
            "spawn_phase": "worker_prompt_delivery",
            "error": f"worker_prompt_not_delivered:rework_fresh_relaunch:{refusal}"[:500],
            "finished_at_epoch": _pl.time.time(),
        }
        _pl.write_json_0600(status_path, refused)
        return refused
    return register_relaunched_worker(
        manager,
        request_id=request_id,
        metadata_path=metadata_path,
        metadata=metadata,
        process=process,
        start_ticks=start_ticks,
        status_path=status_path,
        stdout_path=stdout_path,
        stderr_path=stderr_path,
        timeout_seconds=int(metadata.get("timeout_seconds") or 30),
        event_extra={"fresh_relaunch_count": 1, "rework_session_resume": record},
        thread_suffix="fresh-relaunch",
    )


def _is_windows_host() -> bool:
    from . import platform_io

    return platform_io.is_windows()


def _breakaway_creation_flag() -> int:
    import subprocess

    return int(getattr(subprocess, "CREATE_BREAKAWAY_FROM_JOB", 0x01000000))


def popen_breaking_away(
    popen: Callable[..., Any], argv: list[str], *, stdin: Any, **popen_kwargs: Any
) -> Any:
    """Spawn ``argv`` outside the caller's Windows job where the job allows it.

    NF-2026-01094: the MCP server's Windows job dies with its host, taking the
    supervisor with it; break away, and retry once if the job forbids it.  The
    NF-2026-02484 trampoline spawns the real supervisor through here too.
    """
    if _is_windows_host():
        breakaway_kwargs = dict(popen_kwargs)
        breakaway_kwargs["creationflags"] = (
            popen_kwargs.get("creationflags") or 0
        ) | _breakaway_creation_flag()
        try:
            return popen(argv, stdin=stdin, **breakaway_kwargs)
        except PermissionError as exc:
            if getattr(exc, "winerror", None) != 5:
                raise
    return popen(argv, stdin=stdin, **popen_kwargs)


def spawn_with_stdin_payload(
    popen: Callable[..., Any],
    argv: list[str],
    *,
    stdin_payload: bytes | None,
    detach_status_path: Any = None,
    **popen_kwargs: Any,
) -> Any:
    """Start a process and deliver ``stdin_payload`` on its stdin, or fail loud.

    NF-2026-01354: the one place a worker prompt is put on a pipe.  The isolated
    launch, the Claude auth relaunch and the direct launch all spawn here, so a
    second spawn site can no longer quietly hand a prompt-on-stdin CLI
    ``DEVNULL``.  ``None`` keeps ``DEVNULL`` for a plan with no prompt.

    NF-2026-02484: a supervisor spawn passes its status file as
    ``detach_status_path``; where the trampoline applies (see
    ``process_launcher_supervisor_detach.detaches``) the supervisor is started
    outside this process's tree and a handle on its real pid is returned.
    """
    from . import process_launcher as _pl
    from . import process_launcher_supervisor_detach as _detach

    if detach_status_path is not None and _detach.detaches(popen):
        return _detach.spawn_detached_supervisor(
            popen, argv, stdin_payload=stdin_payload,
            status_path=detach_status_path, **popen_kwargs,
        )
    stdin_arg = _pl.subprocess.PIPE if stdin_payload is not None else _pl.subprocess.DEVNULL
    process = popen_breaking_away(popen, argv, stdin=stdin_arg, **popen_kwargs)
    if stdin_payload is None:
        return process
    # NF-2026-01159: this was a fire-and-forget daemon thread that swallowed
    # every write error and closed the pipe in its ``finally`` even when nothing
    # had been written, so a failed or short delivery reached the supervisor as
    # a clean zero-byte EOF -- indistinguishable there from a plan that carries
    # no prompt, and the worker was launched with ``stdin=DEVNULL``.  The feeder
    # is still a thread so a reader that dies before reading cannot wedge this
    # one, but its outcome is now read.  It cannot deadlock on a full pipe: the
    # supervisor drains its whole stdin before it loads the spec or spawns.
    delivery_error: list[str] = []

    def _feed_supervisor_stdin() -> None:
        try:
            # The flushed write IS the delivery, so this is the only failure
            # that can mean the prompt did not land.
            process.stdin.write(stdin_payload)
            process.stdin.flush()
        except Exception as exc:
            delivery_error.append(f"{type(exc).__name__}:{exc}")
        finally:
            # The close is what the reader sees as EOF, and CPython releases
            # the descriptor even when the call raises, so a failure here
            # cannot have cost an already flushed byte and must not reject a
            # delivered prompt.
            try:
                process.stdin.close()
            except Exception:
                pass

    feeder = _pl.threading.Thread(target=_feed_supervisor_stdin, daemon=True)
    feeder.start()
    feeder.join(timeout=60.0)
    if feeder.is_alive():
        delivery_error.append("delivery_timeout")
    if delivery_error:
        # The supervisor refuses a short delivery on its own side too; failing
        # here as well keeps a launch that can never produce work from ever
        # becoming a live request.
        _pl._terminate_process_group(process.pid, grace_seconds=5.0)
        raise _pl.LaunchRejected(
            "worker_prompt_not_delivered:launcher:" + ";".join(delivery_error)[:200]
        )
    return process


def settle_owned_unspawned_commit(
    self: Any, request_id: str, task_id: str, runner: str, adapter_id: str
) -> bool:
    """Retire this process's own provider-less spawn commit, exactly once.

    NF-2026-02640: a launch that failed after ``provider_spawn_committed`` but
    before a provider pid was attached leaves a row whose only owner is this
    long-lived MCP server.  Under the bracketed registry-lock CAS every other
    reviewer transition uses, the row is settled to ``blocked`` only while it
    is still committed, carries no (nor an ambiguous) provider pid, is not in
    ``self._live`` and names this exact process (pid and start ticks) as its
    owner.  A rival owner, an attached provider or an unprovable snapshot is
    left untouched.  The caller owns the reviewer card's own transition.
    """
    from . import process_launcher as _pl

    me = _pl.os.getpid()

    def _decide(proven: Any) -> bool:
        if proven is None or request_id in self._live:
            return False
        latest = proven[0].get(request_id) or {}
        if latest.get("state") != "provider_spawn_committed":
            return False
        provider_pid, provider_ambiguous = _pl._parse_durable_pid(
            latest.get("provider_pid")
        )
        owner_pid, owner_ambiguous = _pl._parse_durable_pid(latest.get("owner_pid"))
        if (
            provider_pid
            or provider_ambiguous
            or owner_ambiguous
            or owner_pid != me
            or latest.get("owner_pid_start_ticks") != _pl._pid_start_ticks(me)
        ):
            return False
        self._blocked(
            str(latest.get("task_id") or task_id),
            runner,
            str(latest.get("topic") or "quality_review"),
            adapter_id,
            "quality_review_launch_failed_before_provider",
            request_id=request_id,
            extra={
                key: latest[key]
                for key in ("reservation_expires_at_epoch", "reviewer_claim_epoch")
                if latest.get(key) is not None
            },
        )
        return True

    return bool(
        self._decide_on_proven_snapshot(self._latest_by_request_stable(), _decide)
    )


def launch_isolated(
    self,
    *,
    task_id: str,
    runner: str,
    topic: str,
    adapter_id: str,
    model: str | None,
    owner_prompt: str,
    timeout_seconds: int,
    quality_review_binding: dict[str, Any] | None = None,
    reserved_request_id: str | None = None,
    prewarm_progress: Callable[..., None] | None = None,
) -> dict[str, Any]:
    """Start one worker in an isolated worktree, or refuse without claiming.

    The implementation is the one that lived in ``ProcessManager`` as
    ``_launch_isolated``; the contract, the ordering of every gate, and every
    receipt it returns are unchanged by the move.  ``self`` is the
    :class:`~aiworkhub.process_launcher.ProcessManager`.
    """
    # Every module-level name this function used while it lived in
    # ``process_launcher`` is re-bound here from that exact module object, so a
    # ``monkeypatch.setattr(process_launcher, name, ...)`` seam still reaches the
    # code below.  The list is the function's complete free-variable set and is
    # asserted against it by ``test_process_launcher_launch_isolated.py``;
    # nothing in the body was rewritten to get here.
    from . import process_launcher as _pl

    LAUNCH_IMPLEMENTED = _pl.LAUNCH_IMPLEMENTED
    LaunchRejected = _pl.LaunchRejected
    MAX_WORKER_STREAM_LOG_BYTES = _pl.MAX_WORKER_STREAM_LOG_BYTES
    Mapping = _pl.Mapping
    Path = _pl.Path
    VSCODE_LM_IN_PROCESS_BACKEND = _pl.VSCODE_LM_IN_PROCESS_BACKEND
    WorkerWorkspace = _pl.WorkerWorkspace
    WorkspaceError = _pl.WorkspaceError
    _LiveProcess = _pl._LiveProcess
    _ReviewerReservationTerminalized = _pl._ReviewerReservationTerminalized
    _VSCODE_LM_IN_PROCESS_ADAPTERS = _pl._VSCODE_LM_IN_PROCESS_ADAPTERS
    _appcontainer_supervisor_env = _pl._appcontainer_supervisor_env
    _bounded_launch_diagnostic = _pl._bounded_launch_diagnostic
    _committed_claim_card = _pl._committed_claim_card
    _enforce_quality_review_launch_binding = _pl._enforce_quality_review_launch_binding
    _external_readonly_dirs = _pl._external_readonly_dirs
    _launch_project_context = _pl._launch_project_context
    _launch_source_graph_request = _pl._launch_source_graph_request
    _legacy_timeout_fields = _pl._legacy_timeout_fields
    _materialize_crash_retry_packet = _pl._materialize_crash_retry_packet
    _materialize_worker_rework_overlay = _pl._materialize_worker_rework_overlay
    _memory_launch_admission = _pl._memory_launch_admission
    _parse_card = _pl._parse_card
    _path_manifest = _pl._path_manifest
    _pid_start_ticks = _pl._pid_start_ticks
    _project_context_delivery = _pl._project_context_delivery
    _provision_worker_mcp_runtime_for_authority = _pl._provision_worker_mcp_runtime_for_authority
    _release_launch_request_resources = _pl._release_launch_request_resources
    _sandbox_backend_for_adapter = _pl._sandbox_backend_for_adapter
    _task_authority_repo = _pl._task_authority_repo
    _terminate_process_group = _pl._terminate_process_group
    _toolchain_authority = _pl._toolchain_authority
    _touch_0600 = _pl._touch_0600
    _utcnow = _pl._utcnow
    _validate_adapter_identity = _pl._validate_adapter_identity
    _validation_only_replay_authorization = _pl._validation_only_replay_authorization
    _vscode_lm_worker_env = _pl._vscode_lm_worker_env
    _worker_launch_cwd = _pl._worker_launch_cwd
    _worker_mcp_session_topic = _pl._worker_mcp_session_topic
    _worker_mcp_source_graph_targets = _pl._worker_mcp_source_graph_targets
    _worker_supervisor_script = _pl._worker_supervisor_script
    _write_terminal_authority_grant = _pl._write_terminal_authority_grant
    build_residual_contract_manifest = _pl.build_residual_contract_manifest
    build_worker_prompt = _pl.build_worker_prompt
    chmod_path = _pl.chmod_path
    cleanup_workspace = _pl.cleanup_workspace
    core = _pl.core
    create_quality_review_workspace = _pl.create_quality_review_workspace
    create_workspace = _pl.create_workspace
    exception_text_with_site = _pl.exception_text_with_site
    hashlib = _pl.hashlib
    json = _pl.json
    kilo_auth = _pl.kilo_auth
    launch_admission = _pl.launch_admission
    launch_gates_open = _pl.launch_gates_open
    make_request_dir = _pl.make_request_dir
    nullcontext = _pl.nullcontext
    os = _pl.os
    preparation_stall_seconds = _pl.preparation_stall_seconds
    process_group_launch_kwargs = _pl.process_group_launch_kwargs
    project_context = _pl.project_context
    provision_opencode_worker_config = _pl.provision_opencode_worker_config
    quality_review = _pl.quality_review
    record_pre_provider_launch_failure = _pl.record_pre_provider_launch_failure
    reviewer_prewarm_capacity = _pl.reviewer_prewarm_capacity
    rework_conflicts_for_launch = _pl.rework_conflicts_for_launch
    runtime_adapters = _pl.runtime_adapters
    sandbox_argv = _pl.sandbox_argv
    subprocess = _pl.subprocess
    sys = _pl.sys
    task_engine = _pl.task_engine
    threading = _pl.threading
    unlink_if_regular = _pl.unlink_if_regular
    uuid = _pl.uuid
    validate_workforce_identity = _pl.validate_workforce_identity
    vscode_lm_bridge = _pl.vscode_lm_bridge
    worker_ai_tools_mcp = _pl.worker_ai_tools_mcp
    worker_launch_env = _pl.worker_launch_env
    write_json_0600 = _pl.write_json_0600
    # NF-2026-02932: imported, not a ``_pl`` seam -- the gate lives in ext12.
    from . import process_launcher_ext12 as _cancel_gate

    if not launch_gates_open():
        return self._blocked(
            task_id, runner, topic, adapter_id,
            "dual_gate_closed: require AIWORKHUB_ALLOW_LAUNCH=1 and AIWORKHUB_ALLOW_WRITES=1",
        )
    if timeout_seconds < 30 or timeout_seconds > 86_400:
        return self._blocked(task_id, runner, topic, adapter_id, "timeout_out_of_range")

    request_id: str | None = None
    workspace: _WorkerWorkspaceT | None = None
    spec_path: _PathT | None = None
    authority_path: _PathT | None = None
    bridge_request: _BridgeRequestT | None = None
    residual_contract_manifest: list[dict[str, Any]] = []
    claimed = False
    provider_env: dict[str, str] | None = None
    kilo_auth_source: _PathT | None = None
    kilo_auth_evidence: dict[str, Any] | None = None
    launch_phase = "preflight"

    def _release_unspawned_artifacts() -> None:
        # The partial artifacts of a launch that never spawned a provider.
        # NF-2026-02606: this runs from the launch-failure handler, so a
        # cleanup or claim-cancel exception never raises out of it.  The VS
        # Code LM claim is cancelled BEFORE the workspace it refers to is
        # deleted, so a claim never outlives its workspace.
        if bridge_request is not None:
            try:
                vscode_lm_bridge.cancel_request(bridge_request)
            except Exception:  # noqa: BLE001 - failure handler never raises
                pass
        if workspace is not None:
            try:
                cleanup_workspace(workspace.repo, workspace.path, workspace.home)
            except Exception:  # noqa: BLE001 - failure handler never raises
                pass
        if spec_path is not None:
            # NF-2026-01354: a launch that never went live leaves no relaunch inputs.
            from . import rework_session_resume as _rsr

            for launch_file in (
                spec_path,
                *relaunch_input_paths(spec_path.parent, str(request_id)),
                _rsr.fresh_prompt_path(spec_path.parent, str(request_id)),
            ):
                unlink_if_regular(launch_file)
        if authority_path is not None:
            unlink_if_regular(authority_path)

    def _abandon_terminalized_reviewer() -> dict[str, Any]:
        # A stale pre-provider owner discovered its exact ``starting``
        # reservation was already terminalized.  Clean up partial artifacts
        # and return a bounded non-ok receipt WITHOUT appending any event for
        # a reservation it does not own, so terminalization stays
        # exactly-once and a live/terminalized reservation is never stolen;
        # only its own provider-less commit row is settled (NF-2026-02640).
        _release_unspawned_artifacts()
        claimed_task_transition = "not_claimed"
        if claimed:
            # The reservation is somebody else's to terminalize, but the
            # CARD this launch claimed is not: returning here without a
            # transition leaves it ``processing`` under a claim no live
            # owner holds, and nothing else brings a later pass back to
            # it.  The reservation event stays untouched -- this moves the
            # exact claimed task, once, to the truthful failure state.
            claimed_task_transition = "launch_failed"
            failed = task_engine.mark_launch_failed(
                self.repo,
                task_id,
                runner,
                reason="quality_review_reservation_terminalized",
                request_id=request_id or reserved_request_id or "",
            )
            if not failed.get("ok"):
                # Naming the refusal keeps a still-processing card visible
                # in the receipt instead of the caller reading a bounded
                # blocked reason as proof the claim was released.
                claimed_task_transition = (
                    "launch_failure_transition_failed:"
                    + str(failed.get("stderr") or failed.get("stdout") or "")[:200]
                )
        if reserved_request_id is not None:
            # NF-2026-02640: a commit row THIS launch wrote, with no provider
            # ever spawned, is settled here; left alone it holds its lens and
            # a process slot for as long as this MCP server lives.  Imported
            # here, not re-bound as a seam: the helper lives in this module.
            try:
                from .process_launcher_launch_isolated import (
                    settle_owned_unspawned_commit,
                )

                settle_owned_unspawned_commit(
                    self, reserved_request_id, task_id, runner, adapter_id
                )
            except Exception:  # noqa: BLE001 - failure handler never raises
                pass
        return {
            "ok": False,
            "launch_implemented": LAUNCH_IMPLEMENTED,
            "launch_enabled": True,
            "request_id": reserved_request_id,
            "task_id": task_id,
            "runner": runner,
            "topic": topic,
            "adapter_id": adapter_id,
            "state": "blocked",
            "blocked_reason": "quality_review_reservation_terminalized",
            "claimed_task_transition": claimed_task_transition,
            "shell": False,
        }

    try:
        if (
            reserved_request_id is not None
            and not self._reviewer_reservation_still_held(reserved_request_id)
        ):
            raise _ReviewerReservationTerminalized(reserved_request_id)
        _validate_adapter_identity(runner, adapter_id)
        # Materialize completed dependencies' promoted (accepted-but-not-yet-
        # committed) outputs into this dependent's isolated worktree by
        # declaring them as immutable inputs before create_workspace and the
        # B919 input-drift snapshot see the card.
        if reserved_request_id is not None:
            card = self._preflight_card(
                task_id,
                runner,
                topic,
                adapter_id,
                reserved_request_id=reserved_request_id,
            )
        else:
            card = self._preflight_card(task_id, runner, topic, adapter_id)
        request_id = str(
            card.get("request_id") or reserved_request_id or uuid.uuid4().hex
        )
        card.setdefault("request_id", request_id)
        preflight_card = dict(card)
        claimed = core._lifecycle_state(card) == "processing"
        _enforce_quality_review_launch_binding(topic, quality_review_binding)

        card = self._with_dependency_inputs(card)
        replay_authorization = _validation_only_replay_authorization(
            card, task_id
        )
        if replay_authorization is not None:
            from . import process_launcher_ext20

            gate_refusal = ""
            try:
                replay_receipt = self._launch_validation_only_replay(
                    task_id=task_id,
                    runner=runner,
                    topic=topic,
                    adapter_id=adapter_id,
                    model=model,
                    timeout_seconds=timeout_seconds,
                    card=card,
                    authorization=replay_authorization,
                    request_id=request_id,
                    preflight_card=preflight_card,  # NF-2026-01047: the receipt's minting card
                )
            except LaunchRejected as exc:
                # NF-2026-03078: the predecessor can never pass the worker MCP
                # gate (e.g. it ended worker_failed), so the grant can never
                # run; refusing it on every launch stranded the pending card.
                if not process_launcher_ext20.is_predecessor_gate_refusal(exc):
                    raise
                gate_refusal, conflict_paths = str(exc), []
            else:
                conflict_paths = replay_receipt.get("replay_base_conflict_paths")
                if replay_receipt.get("state") != "replay_base_conflict" or not conflict_paths:
                    return replay_receipt
            # NF-2026-02623: the replay rebase hit a regular-file content conflict
            # with canonical, so it can never validate.  Drop the grant (audited as
            # replay_base_conflict:<paths>) and run the ordinary provider rework on
            # the same card in this call; its launch carries the NF-02165 notice.
            # With the grant gone from the persisted card this cannot re-enter here.
            # A gate refusal takes the same audited drop and the same fallthrough;
            # the retained rework_predecessor delta stays on the card.
            if gate_refusal:
                dropped, drop_reason = process_launcher_ext20.drop_grant_for_predecessor_gate(
                    self.repo, task_id, gate_refusal, actor=runner
                )
            else:
                from .promotion_merge import drop_replay_grant_for_base_conflict

                dropped, drop_reason = drop_replay_grant_for_base_conflict(
                    self.repo, task_id, list(conflict_paths), actor=runner
                )
            if not dropped:
                return self._blocked(
                    task_id, runner, topic, adapter_id, drop_reason,
                    request_id=request_id,
                    diagnostic={
                        "execution_mode": "validation_only_replay",
                        "provider_launched": "false",
                    },
                )
            provider_receipt = self._launch_isolated(
                task_id=task_id,
                runner=runner,
                topic=topic,
                adapter_id=adapter_id,
                model=model,
                owner_prompt=owner_prompt,
                timeout_seconds=timeout_seconds,
                quality_review_binding=quality_review_binding,
                reserved_request_id=reserved_request_id,
                prewarm_progress=prewarm_progress,
            )
            fallback_cause = (
                {"replay_predecessor_gate_refusal": gate_refusal}
                if gate_refusal
                else {"replay_base_conflict_paths": list(conflict_paths)}
            )
            return {
                **provider_receipt,
                "replay_fallback": "provider_rework",
                **fallback_cause,
                "replay_grant_dropped": drop_reason,
            }
        model = validate_workforce_identity(
            runner,
            adapter_id,
            model,
            risk_tier=card.get("risk_tier"),
            repo=self.repo,
        )
        executor_model_source: str | None = None
        if adapter_id == "claude_cli":
            # NF-2026-01094: pin the executor model before the advisor
            # decision -- launch model, then the card's, then the workforce
            # route/catalog default for this runner on claude_cli.  Nothing
            # resolvable keeps model None (never the CLI's account default),
            # so the advisor still fails closed as executor_model_unknown.
            from . import process_launcher as _launcher_module

            _route = _launcher_module._CANONICAL_WORKFORCE.get((runner, adapter_id))
            route_default: object = (
                _route["model"]
                if _route is not None and _route.get("enabled") and _route.get("available")
                else None
            )
            if route_default is None:
                try:
                    from . import workforce_catalog

                    _identity = workforce_catalog.catalog_launch_identities(
                        self.repo
                    ).get(runner)
                except Exception:  # noqa: BLE001 - an unreadable catalog pins no model
                    _identity = None
                if isinstance(_identity, Mapping):
                    route_default = _identity.get("model")
            model, executor_model_source = (
                runtime_adapters.resolve_claude_executor_model(
                    model, card_model=card.get("model"), route_default=route_default
                )
            )
            if executor_model_source == "card":
                # A card pin faces the same identity check as a launch pin.
                model = validate_workforce_identity(
                    runner,
                    adapter_id,
                    model,
                    risk_tier=card.get("risk_tier"),
                    repo=self.repo,
                )
            elif executor_model_source == "route_default":
                try:
                    model = validate_workforce_identity(
                        runner,
                        adapter_id,
                        model,
                        risk_tier=card.get("risk_tier"),
                        repo=self.repo,
                    )
                except LaunchRejected as exc:
                    # A refused default is not pinned: run as before, unknown.
                    model = None
                    executor_model_source = (
                        "route_default_refused:" + str(exc)[:120]
                    )
        memory_admission = (
            self._await_reviewer_admission(_memory_launch_admission)
            if reserved_request_id is not None
            else launch_admission.await_memory_admission(
                kind="worker", probe=_memory_launch_admission, wait_seconds=0
            )
        )
        if not memory_admission["admit"]:
            raise LaunchRejected(
                "memory_launch_capacity_denied:"
                + json.dumps(
                    memory_admission, sort_keys=True, separators=(",", ":")
                )
            )
        external_readonly_dirs = _external_readonly_dirs(card, adapter_id)
        read_roots: list[str] = []
        if card.get("read_roots"):
            from .card_read_roots import validate_read_roots

            try:
                read_roots = validate_read_roots(
                    card["read_roots"], repo_root=self.repo
                )
            except ValueError as exc:
                raise LaunchRejected(str(exc)) from exc
        authority_repo = _task_authority_repo(self.repo, card)
        context_result = _launch_project_context(
            self.repo, card, quality_review_binding
        )
        # Load the BYOK credential (deepseek_copilot_cli) BEFORE claim-start.
        # A missing/invalid credential raises here, leaving the task
        # pending/unclaimed -- never claim on a missing credential.
        provider_env, model = self._resolve_provider_env(adapter_id, model)
        if adapter_id == runtime_adapters.GROK_KILO_ADAPTER:
            try:
                kilo_auth_source = kilo_auth.resolve_kilo_auth_source(
                    home=Path.home(),
                    xdg_data_home=os.environ.get("XDG_DATA_HOME") or None,
                    platform_name=os.name,
                )
            except kilo_auth.KiloAuthError as exc:
                raise LaunchRejected(
                    f"grok_kilo_auth_unavailable:{exc.reason}"
                ) from exc
        sandbox_backend = _sandbox_backend_for_adapter(adapter_id)
        # NF-2026-02238: read_roots on Landlock too, and enforced deny_read.
        # NF-2026-01004: a read surface no backend enforces is refused as
        # read_allowlist_unenforceable unless the owner opted out.
        from . import linux_read_roots, workspace_prepare

        try:
            deny_read = linux_read_roots.validate_deny_read(card.get("deny_read"))
            read_allowlist = linux_read_roots.check_read_allowlist(
                sandbox_backend, read_roots=read_roots, deny_read=deny_read
            )
            # NF-2026-03047: an AppContainer worker cannot open a read root
            # through its host path, so its files are seeded into the worktree
            # (bounded) and the prompt names them -- or the launch is refused
            # here, before the reservation, claim or provider.  Other backends
            # get ([], owner_prompt) back unchanged.
            from . import card_read_roots as _card_read_roots
            from .process_launcher_research_prompt import MAX_OWNER_PROMPT_BYTES

            read_root_seed, worker_owner_prompt = _card_read_roots.plan_read_root_seed(
                sandbox_backend,
                read_roots,
                repo_root=self.repo,
                owner_prompt=owner_prompt,
                owner_prompt_cap=MAX_OWNER_PROMPT_BYTES,
            )
        except ValueError as exc:
            raise LaunchRejected(str(exc)) from exc
        if quality_review_binding is not None and read_root_seed:
            # The reviewer workspace and prompt are built elsewhere and would
            # carry neither the seeded files nor the note: refuse, never launch
            # a reviewer with unreadable input.
            raise LaunchRejected(
                f"{_card_read_roots.READ_ROOT_SEED_REFUSAL}:quality_review_unsupported:"
                f"{len(read_root_seed)}_files"
            )
        # Always overwritten: the key is the launcher's own channel, so a value a
        # card arrived with never reaches the seed closure unvetted.
        workspace_card = {**card, _card_read_roots.READ_ROOT_SEED_KEY: read_root_seed}
        # NF-2026-02497: refuse a card the finalizer would refuse from its
        # launch-fixed inputs.  It runs after every existing identity,
        # admission, read-surface and backend refusal (so each keeps its own
        # reason and order) and before the reservation, workspace, claim or
        # provider.  The validation-only replay lane above re-validates a
        # retained candidate and launches no provider, so it is not gated;
        # reviewers provision via create_quality_review_workspace, not the
        # seed closure.
        if quality_review_binding is None:
            from . import launch_preflight as _launch_preflight

            _launch_preflight.refuse_unwinnable_launch(self.repo, card, LaunchRejected)
        prepare_receipt: dict[str, Any] | None = None
        launch_phase = "workspace_and_runtime_provision"
        reservation_ctx = (
            nullcontext()
            if reserved_request_id is not None
            else self._launch_reservation({
                "request_id": request_id,
                "task_id": task_id,
                "runner": runner,
                "topic": topic,
                "adapter_id": adapter_id,
                "model": model,
                "timeout_seconds": timeout_seconds,
                "authority": f"coordinator_claim_isolated_worktree_{sandbox_backend}",
                "sandbox_backend": sandbox_backend,
                # NF-2026-02594: if this process dies before the spawn, the
                # next reconcile retires the row instead of waiting for expiry.
                "owner_pid": os.getpid(),
                "owner_pid_start_ticks": _pid_start_ticks(os.getpid()),
                "project_context": (
                    context_result.metadata if context_result is not None else None
                ),
            })
        )
        with reservation_ctx:
            make_request_dir(self.process_dir, parents=True, exist_ok=True)
            chmod_path(self.process_dir, 0o700)
            stdout_path = self.process_dir / f"{request_id}.stdout.log"
            stderr_path = self.process_dir / f"{request_id}.stderr.log"
            status_path = self.process_dir / f"{request_id}.supervisor.json"
            cancel_path = self.process_dir / f"{request_id}.cancel.json"
            metadata_path = self.process_dir / f"{request_id}.request.json"
            spec_path = self.process_dir / f"{request_id}.supervisor-spec.json"
            _touch_0600(stdout_path)
            _touch_0600(stderr_path)

            review_packet_path: _PathT | None = None
            review_workspace_evidence: dict[str, Any] | None = None
            rework_overlay_path: _PathT | None = None
            rework_overlay_packet: dict[str, Any] | None = None
            crash_retry_packet_path: _PathT | None = None
            crash_retry_packet: dict[str, Any] | None = None
            rework_conflicts: list[dict[str, Any]] | None = None
            rework_conflicts_persisted = ""
            if quality_review_binding is not None:
                source_workspace = WorkerWorkspace.from_metadata(
                    dict(quality_review_binding["source_workspace"])
                )
                # NF-2026-02267: name the reviewer worktree materialization in
                # the preparation evidence, so a slow seed/overlay is reported
                # as this phase rather than a bare isolated_launch_started.
                if prewarm_progress is not None:
                    prewarm_progress("quality_review_workspace_materialize_started")
                workspace, review_workspace_evidence = create_quality_review_workspace(
                    source_workspace,
                    request_id,
                    quality_review_binding["candidate_paths"],
                    adapter_id,
                    quality_review_binding.get("read_only_input_paths") or (),
                )
                if prewarm_progress is not None:
                    prewarm_progress("quality_review_workspace_materialize_complete")
                review_packet_path = (
                    workspace.home
                    / "task_mcp_worker_runtime"
                    / "quality_review_packet.json"
                )
                # The packet written into the reviewer's runtime is the exact
                # bytes packet_read, submit and the receipt verifier bind to.
                # It must carry this lens's scope and no other: the launcher
                # derives it with ``quality_reviewer.build_lens_packet`` and a
                # packet still carrying every lens here is a contract error,
                # not a bigger file to ship.  A packet without scoped audits
                # (synthetic fixtures, no Source Graph scope) has nothing to
                # check.
                review_packet = dict(quality_review_binding["packet"])
                review_candidate = review_packet.get("candidate")
                review_scopes = (
                    review_candidate.get("scoped_audits")
                    if isinstance(review_candidate, Mapping)
                    else None
                )
                if isinstance(review_scopes, Mapping) and set(review_scopes) != {
                    str(quality_review_binding["lens"])
                }:
                    raise LaunchRejected(
                        "quality_review_packet_lens_scope_mismatch:"
                        + ",".join(sorted(str(key) for key in review_scopes))[:200]
                    )
                write_json_0600(review_packet_path, review_packet)
                # NF-2026-02357: a reject can land between launch entry and
                # here; prewarming a rejected round reads a worktree that no
                # longer exists, so a stale target is refused first.
                recheck_reviewer_target(self, quality_review_binding)
                launch_phase = "quality_review_source_graph_prewarm"
                try:
                    worker_ai_tools_mcp.verify_quality_review_prewarm_authority(
                        authority_repo
                    )
                except worker_ai_tools_mcp.WorkerToolError as exc:
                    raise LaunchRejected(
                        "quality_review_source_graph_authority_unverified:"
                        + str(exc)[:240]
                    ) from exc
                if prewarm_progress is not None:
                    # Launch-side prewarm bound (NF-2026-00027): queue for a
                    # slot, bounded, and fail with a named reason past it.
                    refused = reviewer_prewarm_capacity.wait_for_slot(
                        self,
                        reserved_request_id,
                        prewarm_progress,
                        ceiling=preparation_stall_seconds(),
                        owner_ticks=_pid_start_ticks(os.getpid()),
                    )
                    if refused is not None:
                        raise LaunchRejected(refused)
                    # NF-2026-02688: the slot wait can be long; a reject that
                    # landed during it supersedes the reviewer before prewarm.
                    recheck_reviewer_target(self, quality_review_binding)
                # Prewarm is an optimisation, never a correctness precondition;
                # a size refusal is reported alone (NF-2026-01007).
                try:
                    worker_ai_tools_mcp.prewarm_quality_review_source_graph(
                        review_packet_path,
                        repo=workspace.path,
                        authority_repo=authority_repo,
                    )
                except worker_ai_tools_mcp.WorkerToolError as exc:
                    prewarm_refusal = reviewer_prewarm_refusal(exc, prewarm_progress)
                    if prewarm_refusal is not None:
                        # NF-2026-02688: a reject that landed during the
                        # prewarm removes the round's worktree; that failure
                        # belongs to a stale target, not to the prewarm.
                        try:
                            recheck_reviewer_target(self, quality_review_binding)
                        except LaunchRejected as stale_target:
                            raise stale_target from exc
                        raise prewarm_refusal from exc
                except BaseException:
                    if prewarm_progress is not None:
                        prewarm_progress("reviewer_source_graph_prewarm_failed")
                    raise
                else:
                    if prewarm_progress is not None:
                        prewarm_progress("reviewer_source_graph_prewarm_complete")
                # Any further exception in this block belongs to worker MCP
                # runtime registration, not the reviewer Source Graph
                # prewarm this block just completed -- restore the phase so
                # an unexpected failure there is never misclassified as a
                # prewarm contract/data failure.
                launch_phase = "workspace_and_runtime_provision"
            else:
                workspace = create_workspace(
                    self.repo, request_id, workspace_card, adapter_id
                )
                try:
                    prepare_receipt = workspace_prepare.prepare_once(
                        self.repo, workspace.path, state_dir=self.process_dir
                    )
                except workspace_prepare.WorkspacePrepareError as exc:
                    raise LaunchRejected(str(exc)) from exc
                from .dependency_trees import card_commands, link as link_dependency_trees

                # NF-2026-03088: after the hook, so a hook that installs its own wins.
                link_dependency_trees(self.repo, workspace.path, card_commands(card))
                residual_contract_manifest = build_residual_contract_manifest(
                    workspace, card
                )
                (
                    rework_overlay_path,
                    rework_overlay_packet,
                ) = _materialize_worker_rework_overlay(
                    workspace,
                    task_id=task_id,
                    card=card,
                )
                (
                    crash_retry_packet_path,
                    crash_retry_packet,
                ) = _materialize_crash_retry_packet(
                    self.process_dir,
                    workspace,
                    task_id=task_id,
                    card=card,
                    rework_overlay_packet=rework_overlay_packet,
                )
                # NF-2026-02723: the rebase's conflicts (or those a terminal
                # retry carried) go to the prompt and into durable task state;
                # a failed durable write is a bounded pre-claim LaunchRejected,
                # so no worker starts whose conflicts a retry could not recover.
                rework_conflicts = rework_conflicts_for_launch(
                    card, rework_overlay_packet
                )
                if rework_conflicts:
                    rework_conflicts_persisted = _persist_rework_conflicts_or_reject(
                        self.repo, task_id, request_id, runner, rework_conflicts
                    )
            if adapter_id == runtime_adapters.GROK_KILO_ADAPTER:
                if kilo_auth_source is None:
                    raise LaunchRejected("grok_kilo_auth_unavailable:source_unresolved")
                try:
                    projection = kilo_auth.project_xai_auth(
                        kilo_auth_source, workspace.home
                    )
                except kilo_auth.KiloAuthError as exc:
                    # Never include the coordinator auth path or provider
                    # record in launch evidence.  The typed reason is
                    # sufficient for a bounded pre-claim failure.
                    raise LaunchRejected(
                        f"grok_kilo_auth_unavailable:{exc.reason}"
                    ) from exc
                kilo_auth_evidence = {
                    "provider": projection.provider,
                    "status": projection.status,
                    "destination_bytes": projection.destination_bytes,
                    "destination_sha256": projection.destination_sha256,
                }
            worker_source_graph_targets = _worker_mcp_source_graph_targets(context_result)
            worker_session_topic = _worker_mcp_session_topic(context_result, topic)
            worker_mcp_runtime = _provision_worker_mcp_runtime_for_authority(
                workspace,
                request_id=request_id,
                task_id=task_id,
                runner=runner,
                topic=topic,
                backend=sandbox_backend,
                authority_repo=authority_repo,
                source_graph_targets=worker_source_graph_targets,
                allowed_writes=[str(value) for value in card.get("allowed_writes") or []],
                session_topic=worker_session_topic,
                quality_review_packet_path=review_packet_path,
                rework_overlay_path=rework_overlay_path,
            )
            vscode_source_graph_request = _launch_source_graph_request(
                card, quality_review_binding
            )
            vscode_source_graph_result: dict[str, Any] | None = None
            if (
                adapter_id in _VSCODE_LM_IN_PROCESS_ADAPTERS
                and isinstance(vscode_source_graph_request, dict)
                and vscode_source_graph_request.get("query")
            ):
                # Execute the mandatory orientation query before the
                # request enters the editor-host spool.  Calling back over
                # the coordinator's single MCP stdio connection from four
                # concurrent VS Code LM workers caused head-of-line
                # blocking and 90-second bootstrap timeouts.  This uses
                # the exact same immutable worker identity, target scope,
                # HMAC ledger and canonical authority as later live tool
                # calls, so the receipt remains genuine worker-scoped
                # evidence.  Only the first query is prefetched; every
                # implementation/review re-query still uses live MCP.
                source_graph_input = {
                    key: vscode_source_graph_request[key]
                    for key in (
                        "mode", "query", "budget", "target",
                        "bundle_type", "workflow_stage",
                    )
                    if vscode_source_graph_request.get(key) is not None
                }
                source_graph_input.setdefault("mode", "focus")
                source_graph_input.setdefault("workflow_stage", "orientation")
                if rework_overlay_packet is not None:
                    try:
                        worker_ai_tools_mcp._verify_rework_overlay_packet(
                            rework_overlay_packet,
                            task_id,
                            request_id,
                            runner,
                            authority_repo,
                        )
                    except worker_ai_tools_mcp.WorkerToolError as exc:
                        raise LaunchRejected(
                            "vscode_lm_initial_source_graph_prefetch_failed:"
                            + str(exc)[:300]
                        ) from exc
                prefetch_ctx = worker_ai_tools_mcp.WorkerToolContext(
                    task_id=task_id,
                    runner=runner,
                    topic=topic,
                    request_id=request_id,
                    repo=workspace.path,
                    authority_repo=authority_repo,
                    source_graph_targets=tuple(worker_source_graph_targets),
                    allowed_writes=tuple(
                        str(value) for value in card.get("allowed_writes") or []
                    ),
                    session_topic=worker_session_topic,
                    audit_ledger_path=worker_mcp_runtime.audit_ledger_path,
                    audit_hmac_key_path=worker_mcp_runtime.audit_hmac_key_path,
                    quality_review_packet_path=review_packet_path,
                    rework_overlay_packet=rework_overlay_packet,
                    rework_overlay_packet_path=rework_overlay_path,
                    provenance="prefetch",
                )
                try:
                    vscode_source_graph_result = worker_ai_tools_mcp.source_graph_query(
                        prefetch_ctx,
                        **source_graph_input,
                    )
                except worker_ai_tools_mcp.WorkerToolError as exc:
                    raise LaunchRejected(
                        "vscode_lm_initial_source_graph_prefetch_failed:"
                        + str(exc)[:300]
                    ) from exc
                if vscode_source_graph_result.get("ok") is not True:
                    reason = str(
                        vscode_source_graph_result.get("reason")
                        or vscode_source_graph_result.get("error")
                        or "source_graph_result_not_ok"
                    )
                    raise LaunchRejected(
                        "vscode_lm_initial_source_graph_prefetch_failed:"
                        + reason[:300]
                    )
            launch_phase = "prompt_and_adapter_plan"
            resume_session_id: str | None = None
            resume_record: dict[str, Any] | None = None
            fresh_prompt: str | None = None
            if quality_review_binding is not None:
                private_tool_name = "aiworkhub_worker_quality_review_submit"
                prompt = quality_review.assemble_reviewer_prompt(
                    quality_review_binding["packet"],
                    lens=str(quality_review_binding["lens"]),
                    adapter_id=adapter_id,
                    submit_tool_name=private_tool_name,
                    packet_path=(
                        str(review_packet_path) if review_packet_path is not None else None
                    ),
                    packet_root=workspace.home / "task_mcp_worker_runtime",
                    # NF-2026-00667.  The ONE launcher-side line of the
                    # bounded schema-repair turn.  ``core.retry_terminal_
                    # task`` records the refusal that produced THIS launch
                    # on the card it requeued and clears every other
                    # terminal field, so ``terminal_retry.reason`` is
                    # exactly "why the previous attempt at this review was
                    # thrown away" and nothing else -- which is why the
                    # repair is naturally one-shot and needs no new
                    # counter. Deriving the ask stays in
                    # ``quality_review_ingest``, the module that refused
                    # the answer; this only hands it the reason.
                    prior_rejection=str(
                        (card.get("terminal_retry") or {}).get("reason") or ""
                    ),
                )
                prompt_budget = {
                    "schema_id": "aiworkhub.worker_prompt_budget.v1",
                    "mode": "quality_review",
                    "total_bytes": len(prompt.encode("utf-8")),
                    "byte_labels_are_token_truth": False,
                }
            else:
                prompt_budget = {}
                # NF-2026-02519: an eligible claude_cli rework resumes its own
                # predecessor session with a findings-only prompt; any doubt
                # (a new worktree is cwd_changed) runs the fresh full prompt.
                # A local import: pure, never monkeypatched, and no new seam.
                from . import rework_session_resume as _rework_session_resume

                # NF-2026-02671: resume only when the provider transcript is on
                # disk under the config dir this launch uses (the request HOME
                # of a sandboxed launch, or an explicit CLAUDE_CONFIG_DIR); an
                # unsandboxed or unknown location probes as missing -> fresh.
                resume_cwd = _worker_launch_cwd(workspace.path)
                resume_config_dir = _rework_session_resume.claude_config_dir(
                    workspace.home if sandbox_backend else None,
                    provider_env,
                )
                resume_prompt, resume_session_id, resume_record = (
                    _rework_session_resume.plan_rework_launch(
                        card,
                        task_id=task_id,
                        request_id=request_id,
                        adapter_id=adapter_id,
                        model=model,
                        cwd=_worker_launch_cwd(workspace.path),
                        load_predecessor_events=getattr(self, "_request_events", None),
                        transcript_exists=_rework_session_resume.claude_transcript_probe(
                            resume_config_dir, resume_cwd
                        ),
                    )
                    # NF-2026-02723: a findings-only resume prompt would drop the
                    # base-drift conflict block, so conflicts force the fresh one.
                    if not rework_conflicts
                    else ("", None, None)
                )
                full_prompt_args: dict[str, Any] = {
                    "task_id": task_id,
                    "runner": runner,
                    "topic": topic,
                    "request_id": request_id,
                    "card": card,
                    "owner_prompt": worker_owner_prompt,
                    "project_context_bundle": (
                        context_result.prompt_bundle if context_result is not None else ""
                    ),
                    "crash_retry_packet": crash_retry_packet,
                    "adapter_id": adapter_id,
                    "repo_root": self.repo,
                }
                if rework_conflicts:
                    # NF-2026-02723: both the sent and the parked fresh prompt.
                    full_prompt_args["rework_conflicts"] = rework_conflicts
                prompt = resume_prompt or build_worker_prompt(
                    **full_prompt_args, _budget_report=prompt_budget
                )
                if resume_prompt:
                    # NF-2026-02671: parked for the one fresh relaunch a missing
                    # provider transcript can still force; never sent otherwise.
                    fresh_prompt = build_worker_prompt(**full_prompt_args, _budget_report={})
            include_partial_messages = (
                adapter_id == "claude_cli"
                and isinstance(card.get("token_budget"), dict)
                and bool(card["token_budget"])
            )
            # NF-2026-00897.  Derive the canonical reasoning-effort decision and
            # the verified provider/model context window ONCE, from the real card
            # and the canonical workforce model, and thread them into the adapter
            # plan.  The decision is None for any route with no verified effort
            # control (or an unverified model), and only an APPLIED decision ever
            # contributes argv tokens (see runtime_adapters).
            # NF-2026-01697.  A reviewer's effort follows the card under review
            # and the lens, not the reviewer card; an unreadable target card
            # stays None and the policy then fails closed to a high-risk target.
            review_target_card: dict[str, Any] | None = None
            if quality_review_binding is not None:
                _review_target_id = str(quality_review_binding["target_task_id"])
                try:
                    review_target_card = _parse_card(
                        self._show_task(_review_target_id), _review_target_id
                    )
                except LaunchRejected:
                    review_target_card = None
            reasoning_decision = runtime_adapters.resolve_adapter_reasoning(
                adapter_id,
                card,
                is_reviewer=quality_review_binding is not None,
                model=model,
                target_card=review_target_card,
                lens=(
                    str(quality_review_binding["lens"])
                    if quality_review_binding is not None
                    else None
                ),
            )
            context_capacity = runtime_adapters.resolve_context_capacity(
                adapter_id,
                model,
            )
            if adapter_id in _VSCODE_LM_IN_PROCESS_ADAPTERS:
                bridge_request = vscode_lm_bridge.create_request(
                    repo=self.repo,
                    request_id=request_id,
                    workspace_path=workspace.path,
                    workspace_home=workspace.home,
                    prompt=prompt,
                    model=str(model or runtime_adapters.GLM_DEFAULT_MODEL),
                    allowed_writes=workspace.allowed_writes,
                    required_outputs=card.get("required_outputs"),
                    workspace_parent_baseline=workspace.parent_baseline,
                    timeout_seconds=timeout_seconds,
                    source_graph_request=vscode_source_graph_request,
                    source_graph_result=vscode_source_graph_result,
                    request_kind=(
                        "quality_review"
                        if quality_review_binding is not None
                        else "worker"
                    ),
                    card=card,
                    token_budget=(
                        dict(card["token_budget"])
                        if isinstance(card.get("token_budget"), dict)
                        else None
                    ),
                    **(
                        {
                            "target_card": review_target_card,
                            "lens": str(quality_review_binding["lens"]),
                        }
                        if quality_review_binding is not None
                        else {}
                    ),
                )
                plan = runtime_adapters.RuntimeAdapterPlan(
                    adapter_id=adapter_id,
                    argv=[sys.executable, "-m", "aiworkhub.vscode_lm_worker"],
                    cwd=str(workspace.path),
                    executable=sys.executable,
                    launchable=True,
                    manual_only=False,
                    validation_ok=True,
                    validation_reason="",
                    reasoning_decision=reasoning_decision,
                    context_capacity=context_capacity,
                )
                provider_env = _vscode_lm_worker_env(
                    provider_env,
                    worker_mcp_runtime.package_import_root,
                )
            else:
                plan = self._build_adapter(
                    adapter_id=adapter_id,
                    prompt=prompt,
                    repo=workspace.path,
                    model=model,
                    outer_sandbox_backend=sandbox_backend,
                    additional_readonly_dirs=external_readonly_dirs,
                    include_partial_messages=include_partial_messages,
                    # A read-only card gets a read-only toolset.
                    read_only=bool(card.get("read_only")),
                    # NF-2026-01203: its one extra tool, only with validation declared.
                    **(
                        {"read_only_validation": True}
                        if runtime_adapters.read_only_card_declares_validation(card)
                        else {}
                    ),
                    reasoning_decision=reasoning_decision,
                    context_capacity=context_capacity,
                    **(
                        {"resume_session_id": resume_session_id}
                        if resume_session_id
                        else {}
                    ),
                )
            if not getattr(plan, "launchable", False):
                reason = getattr(plan, "reason", "adapter_not_launchable")
                raise LaunchRejected(reason or "adapter_not_launchable")
            worker_mcp_bridge: dict[str, Any] | None = None
            claude_mcp_config_path = worker_mcp_runtime.claude_mcp_config_path
            if sandbox_backend == "windows_appcontainer" and adapter_id == "claude_cli":
                # NF-2026-00034: the worker MCP server runs on the host, under
                # the supervisor; the contained CLI gets a pipe shim instead.
                claude_mcp_config_path, worker_mcp_bridge = (
                    worker_ai_tools_mcp.appcontainer_mcp_bridge(
                        worker_mcp_runtime,
                        request_id=request_id,
                        home=workspace.home,
                        stderr_path=self.process_dir / f"{request_id}.worker-mcp.stderr.log",
                    )
                )
            if isinstance(plan, runtime_adapters.RuntimeAdapterPlan):
                worker_mcp_config_path = {
                    "claude_cli": claude_mcp_config_path,
                    runtime_adapters.DEEPSEEK_COPILOT_ADAPTER: worker_mcp_runtime.copilot_mcp_config_path,
                    runtime_adapters.GLM_COPILOT_ADAPTER: worker_mcp_runtime.copilot_mcp_config_path,
                }.get(adapter_id)
                if worker_mcp_config_path is not None:
                    plan = runtime_adapters.inject_worker_mcp_config(plan, worker_mcp_config_path)
            # NF-2026-00897.  Detect the installed Claude CLI release once so the
            # effort ceiling recorded on the plan is backed by the actual CLI.
            # The probe is bounded (combined stdout/stderr cap, fast-exit drain,
            # timeout) and never gates the launch; an unreadable release records
            # None.
            claude_cli_release: str | None = None
            if (
                adapter_id == "claude_cli"
                and isinstance(plan, runtime_adapters.RuntimeAdapterPlan)
                and plan.executable
            ):
                probe = runtime_adapters.probe_release(plan.executable)
                if probe.get("ok"):
                    release = probe.get("release")
                    claude_cli_release = str(release) if release else None
            if adapter_id == runtime_adapters.OPENCODE_CLI_ADAPTER:
                # The generated request-local ``awh`` MCP config reaches the
                # worker only through its own environment.  Any refusal is
                # raised here, before the claim and before a supervisor spawns.
                # NF-2026-01503: an owner loopback provider is reachable only
                # through the MCP bridge's shim, so only the AppContainer launch
                # -- the one with a bridge -- gets a relay; others keep the refusal.
                from .appcontainer_loopback_relay import LoopbackRelayPlan

                loopback_relay = (
                    LoopbackRelayPlan(request_id)
                    if sandbox_backend == "windows_appcontainer"
                    else None
                )
                opencode_env = provision_opencode_worker_config(
                    workspace,
                    worker_mcp_runtime,
                    backend=sandbox_backend,
                    authority_repo=authority_repo,
                    model=model,
                    loopback_relay=loopback_relay,
                )
                if loopback_relay is not None:  # sandbox_backend == "windows_appcontainer"
                    # NF-2026-00034 for OpenCode: the contained CLI cannot read the
                    # venv or package root, so the validated server runs on the host.
                    _bridge_config, worker_mcp_bridge = (
                        worker_ai_tools_mcp.appcontainer_mcp_bridge(
                            worker_mcp_runtime,
                            request_id=request_id,
                            home=workspace.home,
                            stderr_path=self.process_dir / f"{request_id}.worker-mcp.stderr.log",
                            adapter_id=adapter_id,
                            loopback_relay=loopback_relay.seal(),
                        )
                    )
                    opencode_env = provision_opencode_worker_config(
                        workspace,
                        worker_mcp_runtime,
                        backend=sandbox_backend,
                        authority_repo=authority_repo,
                        bridge_shim_argv=worker_mcp_bridge["shim_argv"],
                        model=model,
                        loopback_relay=loopback_relay,
                    )
                provider_env = {
                    **(provider_env or {}),
                    **opencode_env,
                }
            # Provision the request-owned temp authority before composing
            # the Landlock command.  sandbox_argv deliberately grants
            # --worker-temp only for an already-provisioned directory;
            # creating TMPDIR later at supervisor spawn leaves provider
            # runtimes unable to create their own nested temp directories.
            launch_env = worker_launch_env(
                adapter_id,
                repo=self.repo,
                request_id=request_id,
                # Only bubblewrap remounts the request HOME under an alias;
                # Landlock and AppContainer see the real directory.
                home=(
                    workspace.home
                    if sandbox_backend
                    in {"landlock", "windows_appcontainer", VSCODE_LM_IN_PROCESS_BACKEND}
                    else None
                ),
                isolated_task_queue_db=True,
                provider_env=provider_env,
                sandbox_backend=sandbox_backend,
                # The advisor kill switch follows this plan's one decision: it
                # is lifted only when this plan's argv carries ``--advisor``.
                advisor_plan=plan,
            )
            if (
                adapter_id == "codex_cli"
                and sandbox_backend == "windows_appcontainer"
            ):
                # Codex does not reliably resolve HOME through Windows
                # known-folder APIs inside AppContainer.  Bind it to the
                # request-local config provisioned above.
                launch_env["CODEX_HOME"] = str(workspace.home / ".codex")
            if sandbox_backend == "windows_appcontainer":
                # NF-2026-01484: hand the supervisor's own LOCALAPPDATA/APPDATA
                # to the child; see _appcontainer_supervisor_env for why.
                _appcontainer_supervisor_env(launch_env)
            worker_argv = sandbox_argv(
                workspace,
                adapter_id,
                list(plan.argv),
                backend=sandbox_backend,
                package_import_root=worker_ai_tools_mcp.resolve_host_package_import_root(),
            )
            try:
                worker_argv, sandbox_visibility, deny_read_spec = (
                    linux_read_roots.prepare_launch_visibility(
                        backend=sandbox_backend,
                        worktree=workspace.path,
                        repo=self.repo,
                        read_roots=read_roots,
                        deny_read=deny_read,
                        plan_path=self.process_dir / f"{request_id}.read-layer.json",
                        worker_argv=worker_argv,
                        write_plan=write_json_0600,
                        workspace_prepare=prepare_receipt,
                        read_allowlist_opt_out=read_allowlist == "owner_opt_out",
                        # NF-2026-01004: a PATH-relative adapter resolves here.
                        launch_path=launch_env.get("PATH"),
                    )
                )
            except ValueError as exc:
                raise LaunchRejected(str(exc)) from exc
            launch_cwd = _worker_launch_cwd(workspace.path)

            # B919: snapshot every declared immutable/dependency input from
            # the canonical repo *before* claim_start_exact, while it is
            # still exactly the input state this launch will validate
            # against. accept_review re-reads the same declared paths
            # from the canonical repo immediately before promotion and
            # fails closed on any drift (B914).
            declared_immutable_inputs = [
                str(p) for p in (card.get("immutable_inputs") or [])
            ]
            # NF-2026-02493: captured before the claim-card swap below, which
            # drops the dependency marker the enriched card carried.
            declared_dependency_materialized_inputs = [
                str(p) for p in (card.get("dependency_materialized_inputs") or [])
            ]
            # NF-2026-02763: audit only -- the validated globs whose live
            # files seeded this worktree, from the very call the seed closure
            # makes, so the record matches the overlay exactly.
            from .worker_materialize import card_materialize_globs

            declared_materialize = card_materialize_globs(card)
            immutable_input_manifest = _path_manifest(
                self.repo, declared_immutable_inputs
            )

            if (
                reserved_request_id is not None
                and not self._reviewer_reservation_still_held(reserved_request_id)
            ):
                raise _ReviewerReservationTerminalized(reserved_request_id)
            if reserved_request_id is None and not claimed:
                # NF-2026-02932: a cancelled reservation is never claimed.
                _cancel_gate.raise_if_cancelled(
                    self, request_id, _cancel_gate.CANCELLED_BEFORE_CLAIM
                )
            launch_phase = "canonical_claim"
            if claimed and reserved_request_id is not None:
                if str(card.get("launch_request_id") or "") != str(request_id):
                    raise LaunchRejected(
                        "claim_start_failed:"
                        "card_scoped_claim_start_ineligible:"
                        + str(core._lifecycle_state(card) or "processing")
                    )
                claim_epoch = card.get("claim_epoch")
                if type(claim_epoch) is not int or claim_epoch < 1:
                    raise LaunchRejected("claim_receipt_invalid:claim_epoch")
            else:
                claim = task_engine.claim_start_exact(
                    self.repo, task_id, runner, topic, request_id=request_id
                )
                if not claim.get("ok"):
                    raise LaunchRejected(
                        "claim_start_failed:"
                        + str(claim.get("stderr") or claim.get("stdout") or "")[:300]
                    )
                card = _committed_claim_card(
                    claim,
                    request_id=request_id,
                    task_id=task_id,
                    runner=runner,
                    topic=topic,
                )
                card["request_id"] = request_id
                receipt = preflight_card.get(_toolchain_authority.RECEIPT_CARD_KEY)
                if isinstance(receipt, Mapping):
                    card[_toolchain_authority.RECEIPT_CARD_KEY] = dict(receipt)
                claimed = True

            prompt_hash = hashlib.sha256(prompt.encode("utf-8")).hexdigest()
            # NF-2026-01159: one encoder decides the prompt bytes.  NF-2026-01354:
            # their hash is recorded so the auth relaunch can prove it replays
            # exactly these bytes and nothing else.
            stdin_payload = runtime_adapters.plan_stdin_payload(plan)
            context_delivery = _project_context_delivery(context_result, prompt_hash)
            effort_receipt = (
                plan.reasoning_receipt
                if isinstance(plan, runtime_adapters.RuntimeAdapterPlan)
                else None
            )
            if effort_receipt is None:
                effort_receipt = getattr(bridge_request, "reasoning_receipt", None)
            if effort_receipt is None:
                try:
                    effort_receipt = runtime_adapters.unsupported_reasoning_receipt(
                        adapter_id,
                        card,
                        is_reviewer=quality_review_binding is not None,
                        target_card=review_target_card,
                        lens=(
                            str(quality_review_binding["lens"])
                            if quality_review_binding is not None
                            else None
                        ),
                        context_capacity=context_capacity,
                    )
                except Exception:
                    effort_receipt = None
            metadata = {
                "schema_id": "aiworkhub.task_mcp.isolated_request.v1",
                "request_id": request_id,
                "task_id": task_id,

                "runner": runner,
                "topic": topic,
                "claim_epoch": card["claim_epoch"],
                "rework_predecessor": (
                    dict(card["rework_predecessor"])
                    if isinstance(card.get("rework_predecessor"), dict)
                    else None
                ),
                "rejection_disposition": (
                    dict(card["rejection_disposition"])
                    if isinstance(card.get("rejection_disposition"), dict)
                    else None
                ),
                # NF-2026-01952: what rework_no_delta_refusal needs to tell a
                # terminal retry of never-reviewed bytes from a rejected rework.
                "terminal_retry": (
                    dict(card["terminal_retry"])
                    if isinstance(card.get("terminal_retry"), dict)
                    else None
                ),
                "review_feedback_present": bool(card.get("review_feedback")),
                "validation_only_replay_authorization": (
                    dict(card["validation_only_replay_authorization"])
                    if isinstance(
                        card.get("validation_only_replay_authorization"), dict
                    )
                    else None
                ),
                "adapter_id": adapter_id,
                "model": model,
                "claude_cli_release": claude_cli_release,
                "provider_stream_mode": (
                    "partial_messages_for_explicit_live_budget"
                    if include_partial_messages
                    else "terminal_events"
                ),
                "reasoning_effort": effort_receipt,
                # NF-2026-01094: where the claude_cli executor ``model`` came
                # from (launch, card, route_default, unresolved, or a refused
                # default); None for every other adapter.
                "executor_model_source": executor_model_source,
                # The advisor decision of the plan whose argv runs:
                # ``advisor_applied:<alias>``, ``advisor_off`` or
                # ``advisor_skipped:<reason>``.  A route that makes no advisor
                # decision records ``not_applicable`` -- never a guessed off.
                "advisor_status": getattr(plan, "advisor_status", None) or "not_applicable",
                **_legacy_timeout_fields(timeout_seconds),
                "token_budget": (
                    dict(token_budget_value)
                    if isinstance(
                        token_budget_value := card.get("token_budget"), dict
                    )
                    else None
                ),
                "stdout_path": str(stdout_path),
                "stderr_path": str(stderr_path),
                "worker_argv": list(worker_argv),
                "worker_cwd": launch_cwd,
                "claude_auth_retry_count": 0,
                "supervisor_status_path": str(status_path),
                "cancel_path": str(cancel_path),
                "metadata_path": str(metadata_path),
                "prompt_sha256": prompt_hash,
                # NF-2026-02519: resumed session or the named fallback reason.
                "rework_session_resume": resume_record,
                "stdin_payload_sha256": (
                    hashlib.sha256(stdin_payload).hexdigest()
                    if stdin_payload is not None
                    else None
                ),
                "prompt_budget": prompt_budget,
                "vscode_lm_bridge": (
                    vscode_lm_bridge.bridge_request_metadata(bridge_request)
                    if bridge_request is not None
                    else None
                ),
                "project_context": (
                    context_result.metadata if context_result is not None else None
                ),
                "project_context_delivery": context_delivery,
                "worker_mcp": {
                    "schema_id": worker_ai_tools_mcp.RUNTIME_SCHEMA_ID,
                    "server_name": worker_mcp_runtime.server_name,
                    "tool_names": list(worker_mcp_runtime.tool_names),
                    "audit_ledger_path": str(worker_mcp_runtime.audit_ledger_path),
                    "audit_hmac_key_path": str(worker_mcp_runtime.audit_hmac_key_path),
                    "claude_mcp_config_path": str(worker_mcp_runtime.claude_mcp_config_path),
                    "copilot_mcp_config_path": str(worker_mcp_runtime.copilot_mcp_config_path),
                    "codex_config_toml_path": str(worker_mcp_runtime.codex_config_toml_path),
                    "kilo_config_path": str(worker_mcp_runtime.kilo_config_path),
                    "kilo_auth": kilo_auth_evidence,
                    "authority_repo": str(authority_repo),
                    "source_graph_targets": worker_source_graph_targets,
                    "allowed_writes": [
                        str(value) for value in card.get("allowed_writes") or []
                    ],
                    "session_topic": worker_session_topic,
                    "source_graph_authority": (
                        {
                            "authority_source": "candidate_overlay",
                            "authority_state": "quality_review_readonly",
                            "target_request_id": str(
                                quality_review_binding["target_request_id"]
                            ),
                            "target_task_id": str(
                                quality_review_binding["target_task_id"]
                            ),
                            "packet_sha256": str(
                                quality_review_binding["packet"]["packet_sha256"]
                            ),
                        }
                        if quality_review_binding is not None
                        else (
                            {
                                "authority_source": "rework_overlay",
                                "authority_state": "request_scoped_predecessor",
                                "packet_path": str(rework_overlay_path),
                                "target_request_id": str(
                                    rework_overlay_packet.get(
                                        "predecessor_request_id"
                                    )
                                ),
                                "target_task_id": str(
                                    rework_overlay_packet.get(
                                        "predecessor_task_id"
                                    )
                                ),
                                "packet_sha256": str(
                                    rework_overlay_packet.get(
                                        "canonical_digest"
                                    )
                                ),
                            }
                            if rework_overlay_packet is not None
                            else {
                            "authority_source": "canonical",
                            "authority_state": "sole_authority",
                            }
                        )
                    ),
                },
                "sandbox_backend": sandbox_backend,
                "sandbox_visibility": sandbox_visibility,
                "validation": list(card.get("validation") or []),
                "validation_roles": list(card.get("validation_roles") or []),
                "work_kind": str(card.get("work_kind") or "generic"),
                **({"resource_class": card["resource_class"]} if card.get("resource_class") else {}),
                "required_outputs": list(card.get("required_outputs") or []),
                "read_only": card.get("read_only") is True,
                "allow_empty_required_outputs": list(
                    card.get("allow_empty_required_outputs") or []
                ),
                "allow_unchanged_required_outputs": list(
                    card.get("allow_unchanged_required_outputs") or []
                ),
                "immutable_inputs": declared_immutable_inputs,
                "dependency_materialized_inputs": declared_dependency_materialized_inputs,
                "materialize": declared_materialize,  # NF-2026-02763 audit
                "immutable_input_manifest": immutable_input_manifest,
                "residual_contract_manifest": residual_contract_manifest,
                # NF-2026-02723: which conflicts the prompt carried and whether
                # the durable task event was written (its named cause if not).
                **(
                    {
                        "rework_base_drift_conflicts": {
                            "paths": [str(item.get("path")) for item in rework_conflicts],
                            "persisted": rework_conflicts_persisted,
                        }
                    }
                    if rework_conflicts
                    else {}
                ),
                "crash_retry_packet": (
                    {
                        "path": str(crash_retry_packet_path),
                        "packet_sha256": str(
                            crash_retry_packet.get("packet_sha256") or ""
                        ),
                        "predecessor_request_id": str(
                            crash_retry_packet.get("predecessor_request_id") or ""
                        ),
                    }
                    if crash_retry_packet is not None
                    else None
                ),
                "external_readonly_dirs": external_readonly_dirs,
                "workspace": workspace.as_metadata(),
                "quality_review": (
                    {
                        "target_request_id": str(
                            quality_review_binding["target_request_id"]
                        ),
                        "target_task_id": str(
                            quality_review_binding["target_task_id"]
                        ),
                        "target_claim_epoch": quality_review_binding[
                            "target_claim_epoch"
                        ],
                        "adapter_id": str(adapter_id),
                        "lens": str(quality_review_binding["lens"]),
                        "packet_sha256": str(
                            quality_review_binding["packet"]["packet_sha256"]
                        ),
                        "packet_path": str(review_packet_path),
                        "workspace": review_workspace_evidence,
                    }
                    if quality_review_binding is not None
                    else None
                ),
            }
            launch_phase = "request_metadata"
            # NF-2026-02154: refuse an oversize request.json here, by name,
            # before it is written, instead of at a later rework, crash-retry
            # or accept.  Imported locally: this body's globals are its seams.
            from .request_metadata_limits import check_request_metadata_payload

            check_request_metadata_payload(metadata)
            write_json_0600(metadata_path, metadata)
            authority_path = self._terminal_authority_grant_path(request_id)
            launch_phase = "terminal_authority"
            _write_terminal_authority_grant(
                authority_path,
                self._terminal_authority_key(),
                repo=self.repo,
                task_id=task_id,
                runner=runner,
                topic=topic,
                request_id=request_id,
            )
            launch_phase = "supervisor_spec"
            appcontainer_identity_fields: dict[str, str] = {}
            if sandbox_backend == "windows_appcontainer":
                platform_name = sys.platform
                try:
                    canonical_repo_id = project_context.repository_state.inspect_repository(
                        authority_repo
                    ).manifest.repo_id
                except project_context.repository_state.RepositoryStateError as exc:
                    # No canonical repository identity means no repo-scoped
                    # AppContainer profile can be derived.  Refuse here, before
                    # the supervisor is spawned, rather than handing the
                    # supervisor a spec it would have to guess an identity for.
                    raise LaunchRejected(
                        f"windows_appcontainer_repo_identity_unavailable:{exc}"
                    ) from exc
                try:
                    identity = _appcontainer_supervisor_identity(
                        repo_id=canonical_repo_id,
                        worker_kind=adapter_id,
                        platform=platform_name,
                    )
                except ValueError as exc:
                    raise LaunchRejected(
                        f"windows_appcontainer_identity_invalid:{exc}"
                    ) from exc
                # Only the win32 branch shapes a ``backend`` key.  Reaching
                # here without one means the AppContainer sandbox backend was
                # selected on a platform that cannot apply it; defaulting the
                # token in would announce a confinement the supervisor would
                # then refuse, so this fails closed instead.
                if "backend" not in identity:
                    raise LaunchRejected(
                        "windows_appcontainer_backend_platform_mismatch:"
                        f"{platform_name}"
                    )
                appcontainer_identity_fields = {
                    "execution_backend": identity["backend"],
                    "repo_id": identity["repo_id"],
                    "worker_kind": identity["worker_kind"],
                }
            # NF-2026-01159: the supervisor is told how many prompt bytes to
            # expect before it is able to spawn anything.  A count is not the
            # prompt, so the spec, the logs and the receipts still carry no
            # prompt text and the argv still carries no positional prompt.
            supervisor_spec = {
                "argv": worker_argv,
                "cwd": launch_cwd,
                **_legacy_timeout_fields(timeout_seconds),
                "status_path": str(status_path),
                "cancel_path": str(cancel_path),
                "stdout_path": str(stdout_path),
                "stderr_path": str(stderr_path),
                "max_output_bytes": MAX_WORKER_STREAM_LOG_BYTES,
                "adapter_id": adapter_id,
                "token_budget": metadata.get("token_budget"),
                **(
                    {
                        runtime_adapters.WORKER_PROMPT_BYTES_SPEC_KEY: len(
                            stdin_payload
                        )
                    }
                    if stdin_payload is not None
                    else {}
                ),
                **appcontainer_identity_fields,
                **({"worker_mcp_bridge": worker_mcp_bridge} if worker_mcp_bridge else {}),
                **({"read_roots": read_roots} if read_roots else {}),
                **deny_read_spec,
            }
            write_json_0600(spec_path, supervisor_spec)
            if adapter_id == "claude_cli" and stdin_payload is not None:
                # NF-2026-01354: the only adapter with an auth relaunch keeps
                # what that relaunch must replay byte for byte; the request
                # finalizer deletes both once no relaunch can follow.
                prompt_path, relaunch_spec_path = relaunch_input_paths(
                    self.process_dir, request_id
                )
                write_json_0600(relaunch_spec_path, supervisor_spec)
                _touch_0600(prompt_path)
                prompt_path.write_bytes(stdin_payload)
                if fresh_prompt:
                    # NF-2026-02671: a resumed run that finds no transcript is
                    # relaunched fresh, which needs the FULL prompt, not the
                    # findings-only one this launch sends.
                    fresh_prompt_file = _rework_session_resume.fresh_prompt_path(
                        self.process_dir, request_id
                    )
                    _touch_0600(fresh_prompt_file)
                    fresh_prompt_file.write_bytes(fresh_prompt.encode("utf-8"))

            supervisor = _worker_supervisor_script()
            # landlock confines the *real* isolated workspace.home
            # directory directly, so HOME must literally be that path.
            # bubblewrap instead remounts workspace.home onto the string
            # from worker_workspace.bubblewrap_home_env_value() inside
            # its own mount namespace (see sandbox_argv); passing
            # home=None here makes sanitized_env() seed that identical
            # shared string as HOME so the two line up by construction,
            # not by two independently-coincidental Path.home() calls
            # (B314_F004).
            if (
                reserved_request_id is not None
                and not self._reviewer_spawn_transition(
                    reserved_request_id,
                    binding=quality_review_binding,
                    # The reviewer card is already claimed at this point, so
                    # the committed phase can carry the exact epoch a later
                    # owner/provider-dead recovery must bind to.
                    reviewer_claim_epoch=metadata.get("claim_epoch"),
                )
            ):
                raise _ReviewerReservationTerminalized(reserved_request_id)
            if reserved_request_id is None:
                # NF-2026-02932: a cancel that landed after the claim still
                # stops the spawn; the handler releases the claimed card.
                _cancel_gate.raise_if_cancelled(
                    self, request_id, _cancel_gate.CANCELLED_BEFORE_SPAWN
                )
            launch_phase = "supervisor_spawn"
            process = spawn_with_stdin_payload(
                self._popen,
                [sys.executable, str(supervisor), "--spec", str(spec_path)],
                stdin_payload=stdin_payload,
                # NF-2026-02484: outlive a tree kill of this MCP server.
                detach_status_path=status_path,
                cwd=launch_cwd,
                env=launch_env,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                shell=False,
                **process_group_launch_kwargs(os.name),
            )
            started_at = _utcnow()
            launch_phase = "supervisor_pid_identity"
            # A detached supervisor's ticks were read by the trampoline while
            # it still held the supervisor's handle.
            start_ticks = getattr(process, "pid_start_ticks", None)
            if type(start_ticks) is not int:
                start_ticks = _pid_start_ticks(process.pid)
            if start_ticks is None:
                _terminate_process_group(process.pid, grace_seconds=5.0)
                raise LaunchRejected("supervisor_pid_identity_unavailable")
            if reserved_request_id is not None and not (
                self._reviewer_attach_provider_identity(
                    reserved_request_id,
                    pid=process.pid,
                    pid_start_ticks=start_ticks,
                )
            ):
                # Another owner already attached a different provider pid for
                # this exact request/task/packet binding: this spawn is the
                # loser and must never become live or durable.
                _terminate_process_group(process.pid, grace_seconds=5.0)
                raise _ReviewerReservationTerminalized(reserved_request_id)
            live = _LiveProcess(
                request_id=request_id,
                task_id=task_id,
                runner=runner,
                topic=topic,
                adapter_id=adapter_id,
                model=model,
                process=process,
                stdout_path=stdout_path,
                stderr_path=stderr_path,
                started_at=started_at,
                timeout_seconds=timeout_seconds,
                isolated=True,
                metadata_path=metadata_path,
                supervisor_status_path=status_path,
                pid_start_ticks=start_ticks,
                bridge_request=bridge_request,
                claim_epoch=(
                    metadata.get("claim_epoch")
                    if type(metadata.get("claim_epoch")) is int
                    else None
                ),
            )
            with self._lock:
                self._live[request_id] = live
            event = self._append_event({
                "request_id": request_id,
                "task_id": task_id,
                "runner": runner,
                "topic": topic,
                "adapter_id": adapter_id,
                "model": model,
                "reasoning_effort": metadata.get("reasoning_effort"),
                "advisor_status": metadata.get("advisor_status"),
                "state": "running",
                "pid": process.pid,
                "pid_start_ticks": start_ticks,
                "started_at": started_at,
                "timeout_seconds": timeout_seconds,
                "stdout_path": str(stdout_path),
                "stderr_path": str(stderr_path),
                "metadata_path": str(metadata_path),
                "supervisor_status_path": str(status_path),
                "prompt_sha256": prompt_hash,
                # NF-2026-02519: the real worker cwd and the resume decision on
                # the request ledger, so a later rework compares against them.
                "worker_cwd": launch_cwd,
                "rework_session_resume": resume_record,
                "prompt_budget": prompt_budget,
                "project_context": (
                    context_result.metadata if context_result is not None else None
                ),
                "project_context_delivery": context_delivery,
                "workspace_isolated": True,
                "sandbox_backend": sandbox_backend,
                "shell": False,
            })
            thread = threading.Thread(
                target=self._monitor,
                args=(live,),
                name=f"aiworkhub-task-{request_id[:8]}",
                daemon=True,
            )
            thread.start()

        reply = {
            "ok": True,
            "launch_implemented": LAUNCH_IMPLEMENTED,
            "launch_enabled": True,
            "request_id": request_id,
            "task_id": task_id,
            "runner": runner,
            "topic": topic,
            "adapter_id": adapter_id,
            "model": model,
            "state": event["state"],
            "pid": process.pid,
            "card_priority": card.get("priority"),
            "stdout_path": str(stdout_path),
            "stderr_path": str(stderr_path),
            "workspace_isolated": True,
            "sandbox_backend": sandbox_backend,
            "prompt_budget": prompt_budget,
            "shell": False,
            **_legacy_timeout_fields(timeout_seconds),
        }
        # NF-2026-01184: never answer 'running' for a child that already died.
        # Imported here, not re-bound as a seam: the helper lives in this module.
        from .process_launcher_launch_isolated import probe_launch_early_exit

        return probe_launch_early_exit(self, request_id, process, thread, reply)
    except _ReviewerReservationTerminalized:
        return _abandon_terminalized_reviewer()
    except _cancel_gate.LaunchCancelledBeforeClaim as cancelled:
        # NF-2026-02932: cancel already settled this reservation; no claim,
        # no spawn, no second terminal row.
        _release_unspawned_artifacts()
        return _cancel_gate.abandon_cancelled_launch(
            self, cancelled,
            task_id=task_id, runner=runner, topic=topic,
            adapter_id=adapter_id, claimed=claimed,
            launch_implemented=LAUNCH_IMPLEMENTED,
        )
    except Exception as exc:  # noqa: BLE001 - return durable launch diagnostics
        if (
            reserved_request_id is not None
            and not self._reviewer_reservation_still_held(reserved_request_id)
            and not self._reviewer_provider_committed(reserved_request_id)
        ):
            # The bounded launch owner terminalized this exact reservation
            # while the stale owner was still preparing and then raised.
            # Avoid a second terminal event; preserve exactly-once
            # terminalization and never steal the terminalized reservation.
            return _abandon_terminalized_reviewer()
        expected = isinstance(
            exc,
            (
                LaunchRejected,
                project_context.ProjectContextError,
                WorkspaceError,
                OSError,
                ValueError,
            ),
        )
        diagnostic = (
            None
            if expected
            else _bounded_launch_diagnostic(
                exc,
                phase=launch_phase,
                repo=self.repo,
            )
        )
        reason = (
            str(exc)
            if expected
            else f"unexpected_launch_error:{type(exc).__name__}:{exc}"
        )
        if isinstance(exc, OSError) and exc.filename is None:
            # NF-2026-01358: a bare "[Errno 13] Permission denied" names no path,
            # so record the phase and raising frame; the str(exc) prefix the
            # failure classifier keys on is kept.
            reason = f"{exception_text_with_site(exc)} launch_phase={launch_phase}"
        if (
            reserved_request_id is None
            and isinstance(exc, LaunchRejected)
            and reason.startswith("task_launch_already_attached:")
        ):
            # A repeated manager launch is an idempotent observation of the
            # live claim, not a new failure episode.  Recording a blocker here
            # would overwrite the original worker's processing ownership and
            # make its later successful finalization fail closed.
            attached_request_id = reason.partition(":")[2]
            return {
                "ok": False,
                "launch_implemented": LAUNCH_IMPLEMENTED,
                "launch_enabled": True,
                "request_id": attached_request_id,
                "existing_request_id": attached_request_id,
                "task_id": task_id,
                "runner": runner,
                "topic": topic,
                "adapter_id": adapter_id,
                "state": "already_attached",
                "blocked_reason": reason,
                "idempotent": True,
                "shell": False,
            }
        # NF-2026-02932: a launch whose reservation was cancelled never claims
        # the card here either, and records no blocker or admission deferral.
        cancelled_cause = (
            _cancel_gate.locked_cancel_cause(self, request_id)
            if reserved_request_id is None and not claimed and request_id
            else ""
        )
        if cancelled_cause:
            _release_unspawned_artifacts()
            return _cancel_gate.abandon_cancelled_launch(
                self,
                _cancel_gate.LaunchCancelledBeforeClaim(
                    request_id, _cancel_gate.CANCELLED_BEFORE_CLAIM, cancelled_cause
                ),
                task_id=task_id, runner=runner, topic=topic,
                adapter_id=adapter_id, claimed=False,
                launch_implemented=LAUNCH_IMPLEMENTED,
            )
        # Provisioned failures must become recoverable blocked claim episodes.
        claim_release_retained = False
        # Capacity refusals never claimed the card; queue it instead of failing it.
        admission_receipt = (
            self._admission_deferral(
                task_id, runner, topic, adapter_id, reason, request_id
            )
            if reserved_request_id is None
            and not claimed
            and isinstance(exc, LaunchRejected)
            else None
        )
        if (
            admission_receipt is None
            and not claimed
            and workspace is not None
            and request_id
        ):
            failed_claim = task_engine.claim_start_exact(
                self.repo, task_id, runner, topic, request_id=request_id
            )
            if failed_claim.get("ok"):
                claimed = True
                card = _committed_claim_card(
                    failed_claim, request_id=request_id, task_id=task_id,
                    runner=runner, topic=topic,
                )
            else:
                detail = failed_claim.get("stderr") or failed_claim.get("stdout") or ""
                reason += ":launch_failure_claim_failed:" + str(detail)[:200]
        # NF-2026-02357: a superseded-target reviewer is finalized SUPERSEDED,
        # never released into blocked; on failure the release path still runs.
        superseded_reviewer = (
            reserved_request_id is not None
            and isinstance(exc, LaunchRejected)
            and finalize_superseded_reviewer(
                self, task_id, reason, quality_review_binding
            )
        )
        if superseded_reviewer:
            pass
        elif claimed:
            claim_epoch = card.get("claim_epoch")
            if reserved_request_id is not None and (
                type(claim_epoch) is int and claim_epoch >= 1
            ):
                blocked_result, claim_release_retained = (
                    self._release_or_retain_reviewer_claim_after_launch_failure(
                        request_id=reserved_request_id, task_id=task_id,
                        runner=runner, reviewer_claim_epoch=claim_epoch,
                        reason=reason,
                    )
                )
            else:
                blocked_result = task_engine.mark_launch_failed(
                    self.repo, task_id, runner, reason=reason[:500],
                    request_id=request_id or reserved_request_id or "",
                )
            if not blocked_result.get("ok"):
                release_detail = str(
                    blocked_result.get("stderr") or blocked_result.get("stdout")
                    or blocked_result.get("error") or ""
                )[:200]
                reason += ":launch_failure_transition_failed:" + release_detail
        elif admission_receipt is None:
            blocker_result = task_engine.record_launch_blocker(
                self.repo, task_id, runner, topic,
                adapter_id=adapter_id, reason=reason,
                # NF-2026-01192.  The claimed branch above already names the
                # request it was launching; this branch dropped it, so the
                # blocker it recorded could not be matched to the dead launch.
                request_id=request_id or reserved_request_id or "",
            )
            if not blocker_result.get("ok"):
                reason += ":launch_blocker_record_failed:" + str(
                    blocker_result.get("stderr") or ""
                )[:200]
        # Cancel the VS Code LM claim BEFORE deleting the request workspace
        # it refers to, so a claim never outlives its workspace.
        # NF-2026-01007: a reviewer's retained live candidate is not a failure.
        # NF-2026-02606: the release never raises, and its errors are appended
        # AFTER the original launch cause already at the head of ``reason``.
        release_errors = launch_release_failures(
            _release_launch_request_resources(
                bridge_request=bridge_request, workspace=workspace
            ),
            reviewer=quality_review_binding is not None,
        )
        for release_error in release_errors:
            reason += ":" + release_error
        if spec_path is not None:
            # NF-2026-01354: a launch that never went live leaves no relaunch inputs.
            from . import rework_session_resume as _rsr

            for launch_file in (
                spec_path,
                *relaunch_input_paths(spec_path.parent, str(request_id)),
                _rsr.fresh_prompt_path(spec_path.parent, str(request_id)),
            ):
                unlink_if_regular(launch_file)
        if authority_path is not None:
            unlink_if_regular(authority_path)
        if admission_receipt is not None:
            return admission_receipt

        # NF-2026-02606: a request that never spawned a provider leaves no
        # supervisor file or log, so record its cause durably under the id the
        # caller will query (minted here when the launch never assigned one).
        # The writer never raises and is a no-op once a supervisor file exists.
        minted_request_id = (
            None if (request_id or reserved_request_id) else uuid.uuid4().hex
        )
        record_error = record_pre_provider_launch_failure(
            getattr(self, "process_dir", None),
            request_id=str(request_id or reserved_request_id or minted_request_id),
            task_id=task_id,
            runner=runner,
            topic=topic,
            adapter_id=adapter_id,
            reason=reason,
            launch_phase=launch_phase,
            exception_type=type(exc).__name__,
            release_errors=release_errors,
        )
        if record_error:
            reason += ":" + record_error
        if claim_release_retained:
            return {
                "ok": False,
                "launch_implemented": LAUNCH_IMPLEMENTED,
                "launch_enabled": True,
                "request_id": reserved_request_id,
                "task_id": task_id,
                "runner": runner,
                "topic": topic,
                "adapter_id": adapter_id,
                "state": "starting",
                "reason": reason,
                "recovery_state": "starting_reservation_retained",
                "reviewer_claim_epoch": card["claim_epoch"],
            }
        if superseded_reviewer:
            return superseded_reviewer_result(
                self, task_id, runner, topic, adapter_id, reason,
                request_id=request_id, claimed=claimed, diagnostic=diagnostic,
            )
        return self._blocked(
            task_id,
            runner,
            topic,
            adapter_id,
            reason,
            request_id=request_id or minted_request_id,
            state="launch_failed" if claimed else "blocked",
            diagnostic=diagnostic,
        )


def superseded_reviewer_result(
    manager: Any,
    task_id: str,
    runner: str,
    topic: str,
    adapter_id: str,
    reason: str,
    *,
    request_id: str | None,
    claimed: bool,
    diagnostic: dict[str, str] | None,
) -> dict[str, Any]:
    """Receipt for a reviewer launch finalized SUPERSEDED (NF-2026-02357).

    Same shape as the ``_blocked`` launch-failure receipt, but ``state`` is
    ``superseded`` and ``error`` names ``REVIEWER_TARGET_SUPERSEDED`` -- never
    ``launch_failed``.  The ledger row keeps a terminal launcher state
    (``superseded`` is a card status, not a launcher state) so the reserved
    request never dangles.
    """
    from . import process_launcher as _pl

    result = manager._blocked(
        task_id,
        runner,
        topic,
        adapter_id,
        reason,
        request_id=request_id,
        state="launch_failed" if claimed else "blocked",
        diagnostic=diagnostic,
        extra={"error": _pl.quality_review.REVIEWER_TARGET_SUPERSEDED},
    )
    return {**result, "state": "superseded"}


def recheck_reviewer_target(manager: Any, binding: Any) -> None:
    """Refuse a reviewer whose target is no longer the current review request.

    NF-2026-02357: re-reads the target card immediately before the expensive
    prewarm and applies ``quality_review.assess_reviewer_target_identity``.  A
    stale target raises ``LaunchRejected("quality_review_target_superseded:
    <target_request_id>")``, which :func:`finalize_superseded_reviewer` routes
    to a superseded card.
    """
    from . import process_launcher as _pl

    target_task_id = str(binding.get("target_task_id") or "")
    try:
        card: dict[str, Any] | None = _pl._parse_card(
            manager._show_task(target_task_id), target_task_id
        )
    except _pl.LaunchRejected:
        card = None
    stale = _pl.quality_review.assess_reviewer_target_identity(
        target_card=card,
        target_request_id=str(binding.get("target_request_id") or ""),
    )
    if stale is not None:
        raise _pl.LaunchRejected(stale)


def finalize_superseded_reviewer(
    manager: Any, task_id: str, reason: str, binding: Any
) -> bool:
    """True once a superseded-target reviewer card is finalized SUPERSEDED.

    Only a ``quality_review_target_superseded:`` refusal of a reviewer launch
    qualifies; anything else (or a failed transition) returns False so the
    caller's ordinary launch-failure release still runs.
    """
    from . import process_launcher as _pl

    if binding is None or not str(reason).startswith(
        _pl.quality_review.REVIEWER_TARGET_SUPERSEDED + ":"
    ):
        return False
    outcome = supersede_stale_reviewer_card(
        manager,
        task_id,
        reason=reason,
        target_request_id=str(binding.get("target_request_id") or ""),
        target_task_id=str(binding.get("target_task_id") or ""),
        ledger_bound=True,
        allow_processing=True,
    )
    return outcome.get("superseded") is True


def reviewer_launch_target_request_id(manager: Any, request_id: str, event: Any) -> str:
    """The quality-review target request a reviewer request is bound to.

    A later ledger row can replace an earlier one's full payload without
    re-embedding the launch-time ``quality_review`` binding, so the
    durable ``request.json`` is the fallback authority when the latest
    event does not carry it.  Bound as
    ``ProcessManager._reviewer_launch_target_request_id``.
    """
    from . import process_launcher as _pl

    binding = event.get("quality_review")
    if not isinstance(binding, dict):
        metadata_path = manager.process_dir / f"{request_id}.request.json"
        try:
            metadata = _pl.json.loads(metadata_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            metadata = None
        binding = metadata.get("quality_review") if isinstance(metadata, dict) else None
    return str(binding.get("target_request_id") or "").strip() if isinstance(binding, dict) else ""


def stale_reviewer_target_refusal(
    manager: Any,
    *,
    target_card: Any,
    target_request_id: str,
    target_task_id: str,
    reviewer_task_id: str,
) -> dict[str, Any] | None:
    """Launch-entry refusal of a reviewer bound to a superseded round, or None.

    NF-2026-02357: review_ready says nothing about WHICH round is ready.  A
    reviewer bound to a rejected round's request must never start (its
    worktree is gone); its queued card is finalized superseded, not blocked.
    The caller runs this only after the ledger check proved
    ``target_request_id`` is a request OF ``target_task_id``, so a made-up id
    never mutates a card.
    """
    from . import process_launcher as _pl

    stale_target = _pl.quality_review.assess_reviewer_target_identity(
        target_card=target_card, target_request_id=target_request_id
    )
    if stale_target is None:
        return None
    return {
        "ok": False,
        "error": _pl.quality_review.REVIEWER_TARGET_SUPERSEDED,
        "reason": stale_target,
        "target_request_id": target_request_id,
        "current_target_request_id": (
            _pl.quality_review.target_current_review_request_id(target_card)
        ),
        "reviewer_card_superseded": supersede_stale_reviewer_card(
            manager,
            reviewer_task_id,
            reason=stale_target,
            target_request_id=target_request_id,
            target_task_id=target_task_id,
        ),
        "fails_at_launch": True,
        "request_created": False,
    }


def supersede_queued_reviewers(
    manager: Any,
    *,
    latest: Any,
    candidates: Any,
    target_request_id: str,
    reason: str,
) -> list[dict[str, Any]]:
    """Supersede reviewer cards bound to a rejected request with no live process.

    NF-2026-02357: a reviewer card that is pending / admission-deferred has no
    live ledger request, so the reject's cancel loop never reaches it and it
    would later launch against the rejected round.  The parent reject already
    committed: this pass never raises, so the caller's computed ``cancelled``
    receipt is always returned.
    """
    superseded_cards: list[dict[str, Any]] = []
    if not target_request_id or getattr(manager, "repo", None) is None:
        return superseded_cards
    try:
        live_task_ids = {str(event.get("task_id") or "") for _r, event, _m in candidates}
        # Ownership comes ONLY from each reviewer task's newest ledger
        # request: an older request of a reused reviewer task that
        # targeted the rejected round never makes it ledger_bound.
        # Newest = greatest ``timestamp``, ties broken by ledger order.
        newest: dict[str, tuple[tuple[str, int], str, dict[str, Any]]] = {}
        for order, (request_id, event) in enumerate(latest.items()):
            if not isinstance(event, dict):
                continue
            task_id = str(event.get("task_id") or "")
            if not task_id:
                continue
            key = (str(event.get("timestamp") or ""), order)
            held = newest.get(task_id)
            if held is None or key > held[0]:
                newest[task_id] = (key, str(request_id), event)
        ledger_bound = sorted(
            task_id
            for task_id, (_key, request_id, event) in newest.items()
            if str(event.get("topic") or "") == "quality_review"
            and task_id not in live_task_ids
            and manager._reviewer_launch_target_request_id(request_id, event)
            == target_request_id
        )
        queued = sorted(
            set(manager._queued_reviewer_task_ids(target_request_id)) - live_task_ids
        )
        for reviewer_id in sorted(set(queued) | set(ledger_bound)):
            outcome = manager._supersede_stale_reviewer_card(
                reviewer_id,
                reason=f"{reason}:{target_request_id}",
                target_request_id=target_request_id,
                ledger_bound=reviewer_id in ledger_bound,
            )
            if outcome.get("superseded") or not outcome.get("ok"):
                superseded_cards.append(outcome)
    except Exception as exc:  # noqa: BLE001 - reject already committed
        superseded_cards.append({
            "task_id": "",
            "target_request_id": target_request_id,
            "ok": False,
            "superseded": False,
            "state": f"supersede_pass_failed:{type(exc).__name__}",
        })
    return superseded_cards


def queued_reviewer_task_ids(manager: Any, target_request_id: str) -> list[str]:
    """Pending/blocked reviewer cards whose card binding targets one request.

    Read-only and bounded to ``topic='quality_review'`` rows that are not
    archived and whose ``card_json`` contains the request id (an SQL prefilter,
    so non-matching cards are never decoded); the cursor is streamed, and the
    binding is still read with the single owner
    ``quality_review.reviewer_card_target_request_id``, so results are exact.
    """
    from . import process_launcher as _pl

    wanted = str(target_request_id or "").strip()
    if not wanted:
        return []
    _readiness, db_path = _pl.task_store._require_ready(manager.repo)
    conn = _pl.task_store._connect(db_path, readonly=True)
    found: list[str] = []
    try:
        for row in conn.execute(
            "SELECT task_id, card_json FROM tasks WHERE topic='quality_review' "
            "AND status IN ('pending','blocked') AND COALESCE(archived_at,'')='' "
            "AND instr(card_json, ?) > 0",
            (wanted,),
        ):
            try:
                card = _pl.json.loads(str(row["card_json"] or "{}"))
            except ValueError:
                continue
            if _pl.quality_review.reviewer_card_target_request_id(card) == wanted:
                found.append(str(row["task_id"]))
    finally:
        conn.close()
    return sorted(found)


def supersede_stale_reviewer_card(
    manager: Any,
    reviewer_task_id: str,
    *,
    reason: str,
    target_request_id: str,
    target_task_id: str = "",
    ledger_bound: bool = False,
    allow_processing: bool = False,
) -> dict[str, Any]:
    """Finalize one reviewer card bound to a stale target as SUPERSEDED.

    The card must provably belong to ``target_request_id``: its own card
    binding names it, or (no card binding) the caller proved it from the
    ledger (``ledger_bound``) or the card reviews ``target_task_id``.  The
    binding's ``target_task_id`` is read from the SAME mapping
    (``quality_review.reviewer_card_binding``) that named the request.  A
    terminal card is left alone; a ``processing`` card is left to its live
    owner unless that owner is the caller (``allow_processing``).  The
    transition is ``task_store.archive_task(operation="superseded")`` --
    the same atomic helper ``core.supersede_task`` uses -- never blocked.
    """
    from . import process_launcher as _pl

    base = {"task_id": reviewer_task_id, "target_request_id": target_request_id}
    try:
        card = _pl._parse_card(manager._show_task(reviewer_task_id), reviewer_task_id)
    except _pl.LaunchRejected:
        return {**base, "ok": True, "superseded": False, "state": "no_reviewer_card"}
    if str(card.get("topic") or "") != "quality_review":
        return {**base, "ok": False, "superseded": False, "state": "not_a_reviewer_card"}
    binding = _pl.quality_review.reviewer_card_binding(card)
    bound = str(binding.get("target_request_id") or "").strip()
    if bound:
        owned = bound == target_request_id
        bound_task = str(binding.get("target_task_id") or "").strip()
        if owned and target_task_id and bound_task and bound_task != target_task_id:
            return {**base, "ok": True, "superseded": False, "state": "bound_to_other_target"}
    else:
        owned = ledger_bound or (
            bool(target_task_id)
            and str(card.get("review_target_task_id") or "") == target_task_id
        )
    if not owned:
        return {**base, "ok": True, "superseded": False, "state": "bound_to_other_request"}
    status = _pl._canonical_task_status(card)
    if status in _pl.GC_DISPOSED_CANONICAL_STATUSES:
        return {**base, "ok": True, "superseded": False, "state": f"already_terminal:{status}"}
    if status == "processing" and not allow_processing:
        return {**base, "ok": True, "superseded": False, "state": "live_owner"}
    try:
        ok, state = _pl.task_store.archive_task(
            manager.repo,
            reviewer_task_id,
            actor="aiworkhub_process_launcher",
            reason=reason[:200],
            allow_processing=allow_processing,
            operation="superseded",
        )
    except (_pl.task_store.TaskStoreError, _pl.sqlite3.Error, OSError) as exc:
        return {
            **base, "ok": False, "superseded": False,
            "state": f"archive_failed:{type(exc).__name__}",
        }
    return {**base, "ok": bool(ok), "superseded": bool(ok), "state": str(state)}


def bind_review_contract(
    contract: dict[str, Any],
    card: dict[str, Any],
    process_dir: Any,
    target_request_id: str,
) -> None:
    """Bind reviewer contract context from the card and the launch record.

    Immutable inputs are authenticated reviewer contract context and read-only
    workspace materialization authority; candidate path gates stay pure and the
    caller refreshes the packet's canonical digest afterwards.  NF-2026-02238:
    the launch's ``sandbox_visibility`` receipt (what the worker could and
    could not see) is bound as well, when the launch record carries one.
    """
    from .review_packet import launch_sandbox_visibility

    contract["immutable_inputs"] = list(card.get("immutable_inputs") or [])
    sandbox_visibility = launch_sandbox_visibility(process_dir, target_request_id)
    if sandbox_visibility is not None:
        contract["sandbox_visibility"] = sandbox_visibility


def reviewer_prewarm_refusal(
    exc: BaseException,
    progress: Callable[..., Any] | None,
) -> Exception | None:
    """Map a caught reviewer prewarm ``WorkerToolError`` to its launch refusal.

    Prewarm only makes the reviewer's queries fast; it is never a correctness
    precondition, because the sealed packet already carries the candidate.  A
    path Source Graph deliberately does not index (an eval artifact, a
    generated fixture, an unsupported extension) is skipped and recorded, and
    ``None`` is returned.  Every other prewarm failure -- a hash mismatch
    against the sealed packet, an unreadable-but-indexable file, a path-safety
    violation, a clone/backup I/O error -- maps to
    ``quality_review_source_graph_prewarm_failed``.  NF-2026-01007: a packet
    refused on size is not a prewarm failure; the launch reports only that
    refusal, with its measured bytes and limit.  The caller keeps the prewarm
    call itself inline (its ordering after the target re-check is asserted by
    NF-2026-02357) and raises the returned refusal from ``exc``.
    """
    from . import process_launcher as _pl
    from .quality_reviewer import PACKET_TOO_LARGE_PREFIX

    text = str(exc)
    # Only an error whose code IS the size refusal is relabelled: the
    # substring inside any other message (a path in an integrity error) keeps
    # that message's full prewarm-failed reason.
    size_refusal = text.startswith(PACKET_TOO_LARGE_PREFIX)
    skip = _pl.quality_review.classify_prewarm_error(text)
    if not size_refusal and skip["tolerated"]:
        if progress is not None:
            progress("reviewer_source_graph_prewarm_skipped_excluded", skip["reason"])
        return None
    if progress is not None:
        progress("reviewer_source_graph_prewarm_failed")
    if size_refusal:
        return _pl.LaunchRejected(text[:240])
    return _pl.LaunchRejected(
        "quality_review_source_graph_prewarm_failed:" + text[:240]
    )


# A cleanup refused because a non-terminal card still names the workspace.
LIVE_CANDIDATE_RETAINED = "cleanup_failed:workspace_cleanup_live_candidate_retained:"


def launch_release_failures(errors: list[str], *, reviewer: bool) -> list[str]:
    """The release errors that are failures of this launch (NF-2026-01007).

    A reviewer launch refused before going live has already moved its card to
    a non-terminal state, so the cleanup hold on that workspace is the
    intended retention of the candidate, not a cleanup failure; chaining it
    onto the refusal buried the real cause.  Every other error is kept.
    """
    return [
        error for error in errors
        if not (reviewer and error.startswith(LIVE_CANDIDATE_RETAINED))
    ]
