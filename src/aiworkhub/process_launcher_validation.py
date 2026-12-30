"""Pure and dependency-injected validation helpers for ``process_launcher``."""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import sys
import time
import uuid
from collections import Counter
from contextvars import ContextVar
from pathlib import Path, PurePosixPath, PureWindowsPath
from threading import Lock
from typing import Any, Callable, Iterable, Mapping, Sequence

from . import (
    quality_evidence,
    terminal_failure_classification,
    validation_inputs,
    validation_output_distill,
    validation_runner,
)
from . import finalize_retry_dispatch as _finalize_dispatch
from .platform_io import atomic_replace
from .promotion_conflict_detail import PROMOTION_CONFLICT_PREFIXES
from . import toolchain_authority as _toolchain_authority
from . import worker_workspace as _worker_workspace
from .validation_compiler_cache import candidate_entries
from .worker_workspace import (
    ValidationEnvironmentBlocked,
    ValidationRunError,
    WorkerWorkspace,
    WorkspaceError,
)

ValidationRunner = Callable[..., list[dict[str, Any]]]
WorkspaceCreator = Callable[..., WorkerWorkspace]
WorkspaceCleanup = Callable[..., None]
RouteResolver = Callable[[Mapping[str, Any]], dict[str, Any]]
CombinedWorkspaceFactory = Callable[..., tuple[WorkerWorkspace, dict[str, Any]]]

_VALIDATION_REPLAY_LOCK = Lock()
ACCEPT_UNION_REUSE_SOURCE = "accept_union"
# NF-2026-02052: rows the worker's verified validation_run(all) produced.
WORKER_VALIDATION_RUN_REUSE_SOURCE = "worker_validation_run"


def worker_validation_run_reuse(metadata):
    """NF-2026-02052: the worker's verified full-snapshot reuse record, or None."""
    from .worker_validation_reuse import load_verified_reuse  # lazy: that module imports this one
    return load_verified_reuse(metadata)


_NAMED_REUSE_SOURCES = frozenset(
    {ACCEPT_UNION_REUSE_SOURCE, WORKER_VALIDATION_RUN_REUSE_SOURCE}
)
_VALIDATION_REPLAYS_IN_FLIGHT: set[tuple[str, str, str]] = set()

# --- NF-2026-01030: the manager-authorized host validation lane -------------
#
# A candidate whose declared validations fail only because the Windows
# AppContainer validation lane cannot do something (symlink WinError 1314,
# SemLock/fork-pool multiprocessing, dedicated-subprocess builds) terminalizes
# as ``validation_failed``/``finalize_failed`` and nothing the hub measures can
# move it: ``validation_runner.row_restriction`` deliberately refuses to
# attribute an in-test failure to the environment.  The remedy is therefore a
# MEASUREMENT in another lane -- never a classification of candidate stdout --
# so a manager opts ONE exact request in and the same declared commands, the
# same toolchain receipt and the same gates run again with the validation route
# forced to the host backend.
MANAGER_HOST_VALIDATION_LANE = "manager_host"
# ``""`` is today's behaviour, byte for byte. Any other value is refused by name.
VALIDATION_LANES: tuple[str, ...] = ("", MANAGER_HOST_VALIDATION_LANE)
# The one existing no-sandbox backend token: ``_sandbox_backend_for_adapter``
# already returns it for the editor-hosted routes and ``run_validations``
# already executes the card's exact shell-free argv under it.  Reused rather
# than restated, so this lane adds no second validation runner.
HOST_VALIDATION_LANE_BACKEND = _worker_workspace.VSCODE_LM_IN_PROCESS_BACKEND
HOST_LANE_SEAL_UNVERIFIED = "host_lane_candidate_seal_unverified"
# The only states whose retained candidate is still the review surface, so the
# only ones a host-lane re-measurement can speak about.
HOST_LANE_RETRYABLE_STATES = frozenset({"validation_failed", "finalize_failed"})
PRIOR_LANE_FAILURE_SCHEMA_ID = "aiworkhub.prior_validation_lane_failure.v1"


def normalized_validation_lane(value: Any) -> str:
    """Return the empty default or the host lane; refuse any other by name."""
    lane = str(value or "").strip()
    if lane not in VALIDATION_LANES:
        raise WorkspaceError(f"validation_lane_unsupported:{lane[:120]}")
    return lane


def is_manager_host_lane(metadata: Mapping[str, Any]) -> bool:
    """Whether this exact request or route is recorded in the host lane."""
    return (
        normalized_validation_lane(metadata.get("validation_lane"))
        == MANAGER_HOST_VALIDATION_LANE
    )


def prior_lane_failure_digest(
    rows: Iterable[Mapping[str, Any]], *, backend: str
) -> str:
    """Digest exactly the failing rows of the lane this retry is leaving."""
    payload = {
        "schema_id": PRIOR_LANE_FAILURE_SCHEMA_ID,
        "backend": str(backend or ""),
        "rows": [
            {
                "command": str(row.get("command") or ""),
                "returncode": row.get("returncode"),
                "timed_out": bool(row.get("timed_out")),
                "restriction": str(row.get("restriction") or ""),
                "execution_boundary": str(row.get("execution_boundary") or ""),
            }
            for row in rows
            if isinstance(row, Mapping) and validation_runner._is_failing_row(row)
        ],
    }
    return hashlib.sha256(
        json.dumps(
            payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True
        ).encode("utf-8")
    ).hexdigest()


def host_lane_receipt_stamp(metadata: Mapping[str, Any]) -> dict[str, Any]:
    """The lane fields every host-lane receipt row and event must carry.

    ``{}`` for a request without the opt-in, so a receipt row, a lifecycle
    event and a route produced outside the host lane stay byte-identical.
    """
    if not is_manager_host_lane(metadata):
        return {}
    return {
        "validation_lane": MANAGER_HOST_VALIDATION_LANE,
        "prior_validation_lane": str(metadata.get("prior_validation_lane") or ""),
        "prior_lane_failure_digest": str(
            metadata.get("prior_lane_failure_digest") or ""
        ),
    }


def host_lane_request_metadata(
    latest_event: Mapping[str, Any], metadata: Mapping[str, Any]
) -> dict[str, Any]:
    """The lane facts persisted on the request before finalization re-runs."""
    prior_backend = str(
        latest_event.get("sandbox_backend") or metadata.get("sandbox_backend") or ""
    )
    rows = latest_event.get("validation")
    return {
        "validation_lane": MANAGER_HOST_VALIDATION_LANE,
        "prior_validation_lane": prior_backend,
        "prior_lane_failure_digest": prior_lane_failure_digest(
            rows if isinstance(rows, list) else (), backend=prior_backend
        ),
    }


def retained_candidate_seal(
    card: Mapping[str, Any], request_id: str
) -> dict[str, Any]:
    """The seal THIS request recorded at terminalization, or ``{}``.

    ``retained_candidate_seal_evidence`` publishes it inside the terminal
    envelope the card carries -- ``terminal_review`` for a review-visible
    failure, ``terminal_failure`` otherwise.  The request identity is matched
    so a newer attempt's seal can never authorize an older one.
    """
    for key in ("terminal_review", "terminal_failure"):
        envelope = card.get(key)
        if not isinstance(envelope, Mapping):
            continue
        evidence = envelope.get("evidence")
        if not isinstance(evidence, Mapping):
            continue
        identity = evidence.get("request_identity")
        identity = identity if isinstance(identity, Mapping) else {}
        if request_id and request_id in {
            str(evidence.get("request_id") or ""),
            str(identity.get("request_id") or ""),
        }:
            return dict(evidence)
    return {}


def host_lane_seal_refusal(
    seal: Mapping[str, Any],
    observed_path_hashes: Callable[[list[str]], Mapping[str, str | None]],
    current_changed_paths: Iterable[str],
) -> str:
    """Empty when the retained bytes still match the seal, else the reason.

    Absent or incomplete evidence is never a pass: a request whose seal could
    not be taken at terminalization is refused here by the same name as one
    whose retained bytes have since drifted.  ``current_changed_paths`` is the
    retained workspace's changed set as the caller's own enumerator reads it
    NOW, and it is required rather than defaulted: a path that only started
    differing AFTER the seal was taken is absent from the seal, so the per-path
    comparison below could never see it and the host lane would re-measure
    bytes the seal does not speak for.
    """
    sealed = seal.get("changed_path_hashes")
    if not isinstance(sealed, Mapping) or not sealed:
        return f"{HOST_LANE_SEAL_UNVERIFIED}:seal_missing"
    paths = sorted(str(key) for key in sealed)
    if any(not isinstance(sealed[path], str) or not sealed[path] for path in paths):
        return f"{HOST_LANE_SEAL_UNVERIFIED}:seal_incomplete"
    unsealed = sorted({str(path) for path in current_changed_paths} - set(paths))
    if unsealed:
        return (
            f"{HOST_LANE_SEAL_UNVERIFIED}:unsealed_paths:" + ",".join(unsealed[:5])
        )
    observed = observed_path_hashes(paths)
    drifted = [path for path in paths if observed.get(path) != sealed[path]]
    if drifted:
        return (
            f"{HOST_LANE_SEAL_UNVERIFIED}:retained_bytes_changed:"
            + ",".join(drifted[:5])
        )
    return ""


def _validation_boundary_backend(launch_backend: str) -> str | None:
    """Return the backend validations run under for this launch-bound backend.

    NF-2026-00410: the editor-hosted route is where the provider ran, not where
    candidate-authored validation commands may run, so that one launch backend
    is replaced by the real host sandbox.
    """
    if launch_backend != HOST_VALIDATION_LANE_BACKEND:
        return launch_backend
    try:
        return _worker_workspace.select_sandbox_backend()
    except WorkspaceError:
        # run_validations resolves again only when it has commands, then fails closed by name.
        return None


def validation_route_kwargs(
    metadata: Mapping[str, Any],
    sandbox_backend_for_adapter: Callable[[str], str],
) -> dict[str, Any]:
    """Return the validation route, failing on drift from the launch-bound backend."""
    adapter_id = str(metadata.get("adapter_id") or "").strip()
    if not adapter_id:
        raise WorkspaceError("validation_route_adapter_missing")
    recorded_backend = str(metadata.get("sandbox_backend") or "").strip()
    execution_mode = str(metadata.get("execution_mode") or "").strip()
    route: dict[str, Any]
    if is_manager_host_lane(metadata):
        # NF-2026-01030: the manager authorized THIS request's rerun in the
        # host lane, so the launch-bound backend is history rather than drift
        # -- and the sandbox backend is not resolved at all, because the lane
        # exists precisely for hosts where resolving it is the problem.
        # ``worker_workspace.run_validations`` still owns which adapters may
        # execute under this token and refuses the rest by name: the lane
        # forces the route, it never widens that boundary.
        route = {
            "backend": HOST_VALIDATION_LANE_BACKEND,
            "adapter_id": adapter_id,
        }
        if execution_mode == "validation_only_replay":
            route["outer_validation_authority"] = True
        return route
    expected_backend = sandbox_backend_for_adapter(adapter_id)
    route = {
        "backend": _validation_boundary_backend(expected_backend),
        "adapter_id": adapter_id,
    }
    if execution_mode == "validation_only_replay":
        if recorded_backend and recorded_backend not in {
            expected_backend,
            "deterministic_validation",
        }:
            raise WorkspaceError(
                "validation_route_backend_mismatch:"
                f"expected={expected_backend}:recorded={recorded_backend}"
            )
        route["outer_validation_authority"] = True
        return route
    if recorded_backend and recorded_backend != expected_backend:
        raise WorkspaceError(
            "validation_route_backend_mismatch:"
            f"expected={expected_backend}:recorded={recorded_backend}"
        )
    return route


def declared_validation_commands(authority: Mapping[str, Any]) -> list[str]:
    """Return the exact non-empty validation contract from card/metadata."""
    raw = authority.get("validation")
    if raw is None:
        return []
    if not isinstance(raw, (list, tuple)):
        raise WorkspaceError("validation_commands_invalid")
    commands: list[str] = []
    for value in raw:
        if not isinstance(value, str) or not value.strip():
            raise WorkspaceError("validation_command_invalid")
        commands.append(value)
    return commands


def requires_bridge_cancellation(metadata: Mapping[str, Any]) -> bool:
    """Return whether finalization must publish a provider bridge decision."""
    return not (
        str(metadata.get("execution_mode") or "").strip()
        == "validation_only_replay"
        and metadata.get("provider_launched") is False
    )


MYPY_DIAGNOSTIC_RE = re.compile(
    r"^(?P<path>[^:\n]+):\d+(?::\d+)?\s*: error: (?P<message>.+?)"
    r"(?:\s+\[(?P<code>[^\]]+)\])?$"
)


def _exact_module_invocation(row: Mapping[str, Any], module: str) -> bool:
    argv = tuple(
        str(value)
        for value in (row.get("executed_argv") or row.get("argv") or ())
    )
    if not argv:
        return False
    executable = Path(argv[0]).name.lower()
    if executable in {module, f"{module}.exe"}:
        return True
    # worker_workspace executes every ``python -m X`` validation as ``python -P -m X``.
    rest = argv[2:] if argv[1:2] == ("-P",) else argv[1:]
    return bool(
        re.fullmatch(r"python(?:\d+(?:\.\d+)*)?(?:\.exe)?", executable)
        and rest[:2] == ("-m", module)
    )


def exact_schema_mypy_invocation(row: Mapping[str, Any]) -> bool:
    """Accept only the trusted mypy executable or ``python -m mypy``."""
    return _exact_module_invocation(row, "mypy")


def schema_mypy_diagnostics(
    row: Mapping[str, Any],
) -> Counter[tuple[str, str, str]]:
    """Parse exactly the comparable portion of a real mypy failure."""
    if row.get("timed_out") or row.get("returncode") != 1:
        raise WorkspaceError("baseline_mypy_candidate_not_comparable")
    if _worker_workspace._validation_failure_class(row) != "type_check_failure":
        raise WorkspaceError("baseline_mypy_candidate_not_comparable")
    if row.get("stdout_truncated") or row.get("stderr_truncated"):
        raise WorkspaceError("baseline_mypy_output_truncated")
    output = "\n".join(
        (str(row.get("stdout_tail") or ""), str(row.get("stderr_tail") or ""))
    )
    diagnostics: Counter[tuple[str, str, str]] = Counter()
    saw_error = False
    for raw in output.splitlines():
        line = raw.strip()
        if not line or line.startswith("Found ") or line.startswith("Success:"):
            continue
        if " error: " not in line:
            if "Traceback" in line or "INTERNAL ERROR" in line:
                raise WorkspaceError("baseline_mypy_output_malformed")
            continue
        saw_error = True
        match = MYPY_DIAGNOSTIC_RE.fullmatch(line)
        if match is None:
            raise WorkspaceError("baseline_mypy_output_malformed")
        raw_path = match.group("path").replace("\\", "/")
        path_parts = PurePosixPath(raw_path).parts
        if (
            not path_parts
            or raw_path.startswith("/")
            or ".." in path_parts
            or path_parts == (".",)
        ):
            raise WorkspaceError("baseline_mypy_path_invalid")
        path = PurePosixPath(*path_parts).as_posix()
        code = str(match.group("code") or "").strip()
        message = " ".join(match.group("message").split())
        if not code or not message:
            raise WorkspaceError("baseline_mypy_output_malformed")
        diagnostics[(path, code, message)] += 1
    if not saw_error:
        raise WorkspaceError("baseline_mypy_diagnostics_absent")
    return diagnostics


PYTEST_FAILED_ID_CAP = 200
_PYTEST_SUMMARY_RE = re.compile(
    r"^[=\s]*(?P<body>.*?)\s+in\s+\d+(?:\.\d+)?s\b.*$"
)
_PYTEST_SUMMARY_WORD_RE = re.compile(
    r"\b(?:passed|failed|errors?|skipped|deselected|warnings?|xfailed|xpassed)\b"
)
_PYTEST_FAILED_COUNT_RE = re.compile(r"(?<![\w-])(\d+) failed\b")
_PYTEST_ERROR_COUNT_RE = re.compile(r"(?<![\w-])(\d+) errors?\b")


def exact_pytest_invocation(row: Mapping[str, Any]) -> bool:
    """Accept only ``pytest`` or ``python -m pytest`` as the executed argv."""
    return _exact_module_invocation(row, "pytest")


def _is_schema_mypy_row(row: Mapping[str, Any]) -> bool:
    return str(
        row.get("behavioral_role") or ""
    ).lower() in {"schema", "parity"} and exact_schema_mypy_invocation(row)


def _is_suite_vs_base_row(row: Mapping[str, Any]) -> bool:
    return (
        str(row.get("behavioral_role") or "").lower()
        == quality_evidence.VALIDATION_ROLE_SUITE_VS_BASE
        and exact_pytest_invocation(row)
    )


def pytest_failed_node_ids(row: Mapping[str, Any]) -> frozenset[str]:
    """Return the failing/erroring pytest node ids of one validation row."""
    if row.get("timed_out"):
        raise WorkspaceError("baseline_pytest_failures_unparsed")
    if row.get("returncode") == 0:
        return frozenset()
    if row.get("stdout_truncated") or row.get("stderr_truncated"):
        raise WorkspaceError("baseline_pytest_failures_unparsed")
    output = "\n".join(
        (str(row.get("stdout_tail") or ""), str(row.get("stderr_tail") or ""))
    )
    parsed: list[str] = []
    summary_body: str | None = None
    for raw in output.splitlines():
        line = raw.strip()
        if line.startswith(("FAILED ", "ERROR ")):
            entry = validation_output_distill.parse_summary_entry(line)
            if entry is not None:
                parsed.append(entry[0])
            continue
        match = _PYTEST_SUMMARY_RE.match(line)
        if match is not None and _PYTEST_SUMMARY_WORD_RE.search(match.group("body")):
            summary_body = match.group("body")
    if not parsed or summary_body is None:
        raise WorkspaceError("baseline_pytest_failures_unparsed")
    expected = sum(
        int(value)
        for pattern in (_PYTEST_FAILED_COUNT_RE, _PYTEST_ERROR_COUNT_RE)
        for value in pattern.findall(summary_body)
    )
    if expected != len(parsed):
        raise WorkspaceError("baseline_pytest_failures_unparsed")
    return frozenset(parsed)


def _record_pytest_suite_vs_base(
    row: dict[str, Any], baseline_row: Mapping[str, Any], base_oid: str
) -> None:
    candidate_ids = pytest_failed_node_ids(row)
    if not candidate_ids:
        raise WorkspaceError("baseline_pytest_failures_unparsed")
    baseline_ids = pytest_failed_node_ids(baseline_row)
    new = candidate_ids - baseline_ids
    pre_existing = candidate_ids & baseline_ids
    fixed = baseline_ids - candidate_ids
    row["baseline_comparison"] = {
        "schema_id": "aiworkhub.baseline_comparison.v1",
        "kind": "pytest_suite_vs_base",
        "outcome": "baseline_new_failures" if new else "baseline_no_new_failures",
        "base_oid": base_oid,
        "candidate_authority": baseline_validation_identity(row),
        "baseline_authority": baseline_validation_identity(baseline_row),
        "new_count": len(new),
        "pre_existing_count": len(pre_existing),
        "fixed_count": len(fixed),
        "new_failures": sorted(new)[:PYTEST_FAILED_ID_CAP],
        "pre_existing": sorted(pre_existing)[:PYTEST_FAILED_ID_CAP],
        "fixed": sorted(fixed)[:PYTEST_FAILED_ID_CAP],
    }
    if new:
        raise WorkspaceError("baseline_pytest_new_failures")


def baseline_validation_identity(row: Mapping[str, Any]) -> dict[str, Any]:
    """Return execution facts that must match before diagnostics compare."""
    return {
        "declared_command": str(
            row.get("declared_command") or row.get("command") or ""
        ),
        "declared_argv": list(row.get("declared_argv") or row.get("argv") or ()),
        "executed_argv": list(row.get("executed_argv") or row.get("argv") or ()),
        "interpreter_authority": row.get("interpreter_authority"),
        "sandbox_backend": row.get("sandbox_backend"),
        "execution_boundary": row.get("execution_boundary"),
        "cwd": row.get("cwd"),
        "env_override": row.get("env_override"),
        "timeout_seconds": row.get("timeout_seconds"),
    }


def diagnostic_multiset_digest(
    diagnostics: Counter[tuple[str, str, str]],
) -> str:
    payload = [
        {"path": key[0], "code": key[1], "message": key[2], "count": count}
        for key, count in sorted(diagnostics.items())
    ]
    return hashlib.sha256(
        json.dumps(
            payload, ensure_ascii=False, separators=(",", ":"), sort_keys=True
        ).encode()
    ).hexdigest()


def _bounded_pytest_failure_ids(row: Mapping[str, Any]) -> list[str] | None:
    """Sorted, capped failing node ids of one row, or None when unparsable."""
    try:
        return sorted(pytest_failed_node_ids(row))[:PYTEST_FAILED_ID_CAP]
    except WorkspaceError:
        return None


def _compare_baseline_row(
    row: dict[str, Any],
    baseline_rows: Sequence[Mapping[str, Any]],
    is_pytest: bool,
    base_oid: str,
) -> None:
    """Compare one failed candidate row with its single pinned-base run."""
    if len(baseline_rows) != 1:
        raise WorkspaceError("baseline_validation_receipt_count_mismatch")
    baseline_row = dict(baseline_rows[0])
    if baseline_validation_identity(row) != baseline_validation_identity(
        baseline_row
    ):
        raise WorkspaceError("baseline_validation_authority_mismatch")
    if is_pytest:
        _record_pytest_suite_vs_base(row, baseline_row, base_oid)
        return
    candidate_diagnostics = schema_mypy_diagnostics(row)
    baseline_diagnostics = schema_mypy_diagnostics(baseline_row)
    new_diagnostics = sorted(
        (candidate_diagnostics - baseline_diagnostics).elements()
    )
    outcome = (
        "baseline_no_new_diagnostics"
        if not new_diagnostics
        else "baseline_new_diagnostics"
    )
    row["baseline_comparison"] = {
        "schema_id": "aiworkhub.baseline_comparison.v1",
        "outcome": outcome,
        "base_oid": base_oid,
        "candidate_count": sum(candidate_diagnostics.values()),
        "baseline_count": sum(baseline_diagnostics.values()),
        "candidate_digest": diagnostic_multiset_digest(candidate_diagnostics),
        "baseline_digest": diagnostic_multiset_digest(baseline_diagnostics),
        "candidate_authority": baseline_validation_identity(row),
        "baseline_authority": baseline_validation_identity(baseline_row),
        "new_diagnostics": [list(value) for value in new_diagnostics],
    }
    if new_diagnostics:
        raise WorkspaceError("baseline_mypy_new_diagnostics")


# These two refusals already record their own comparison object.
_SELF_RECORDING_REFUSALS = frozenset(
    {"baseline_pytest_new_failures", "baseline_mypy_new_diagnostics"}
)


def _record_baseline_refusal(
    row: dict[str, Any],
    baseline_rows: Sequence[Mapping[str, Any]],
    is_pytest: bool,
    base_oid: str,
    reason: str,
) -> None:
    """Keep the base run's result on the row when a comparison is refused.

    Evidence only: the caller re-raises the original error, so the verdict is
    exactly as strict as before.
    """
    if reason in _SELF_RECORDING_REFUSALS:
        return
    base = dict(baseline_rows[0]) if len(baseline_rows) == 1 else None
    record: dict[str, Any] = {
        "schema_id": "aiworkhub.baseline_comparison.v1",
        "outcome": "baseline_comparison_refused",
        "reason": reason,
        "base_oid": base_oid,
        "base_returncode": None if base is None else base.get("returncode"),
        "base_timed_out": None if base is None else bool(base.get("timed_out")),
        "base_failures": None,
        "candidate_failures": None,
    }
    if is_pytest:
        record["kind"] = "pytest_suite_vs_base"
        record["candidate_failures"] = _bounded_pytest_failure_ids(row)
        if base is not None:
            record["base_failures"] = _bounded_pytest_failure_ids(base)
    if reason == "baseline_validation_authority_mismatch" and base is not None:
        candidate_identity = baseline_validation_identity(row)
        base_identity = baseline_validation_identity(base)
        record["mismatched_fields"] = sorted(
            key
            for key in candidate_identity
            if candidate_identity[key] != base_identity.get(key)
        )
    row["baseline_comparison"] = record


def compare_schema_mypy_baseline(
    workspace: WorkerWorkspace,
    authority: Mapping[str, Any],
    route_metadata: Mapping[str, Any],
    candidate: list[dict[str, Any]],
    *,
    create_workspace: WorkspaceCreator,
    cleanup_workspace: WorkspaceCleanup,
    run_validations: ValidationRunner,
    route_resolver: RouteResolver,
) -> list[dict[str, Any]]:
    """Compare candidate mypy/pytest failures with the pinned-base execution."""
    failed = [
        row
        for row in candidate
        if row.get("timed_out") or row.get("returncode") != 0
    ]
    if not failed or any(
        not (_is_schema_mypy_row(row) or _is_suite_vs_base_row(row))
        for row in failed
    ):
        raise WorkspaceError("baseline_comparison_ineligible")
    if not workspace.base_oid:
        raise WorkspaceError("baseline_base_oid_missing")
    adapter_id = str(route_metadata.get("adapter_id") or "").strip()
    if not adapter_id:
        raise WorkspaceError("baseline_validation_adapter_missing")
    baseline_card = dict(authority)
    baseline_card.pop("rework_predecessor", None)
    baseline_workspace: WorkerWorkspace | None = None
    try:
        baseline_workspace = create_workspace(
            workspace.repo,
            f"baseline_{uuid.uuid4().hex}",
            baseline_card,
            adapter_id,
            pinned_base_oid=workspace.base_oid,
        )
        # NF-2026-02448: the suite-vs-base tree gets the repo hook's untracked
        # assets too, or the base run is red where canonical is green.  It has
        # no candidate delta, so the index already equals the base commit's.
        baseline_workspace, _prepared = _worker_workspace.prepare_validation_tree(
            baseline_workspace, (), prefix="baseline_tree_",
            commands=[str(row.get("declared_command") or row.get("command") or "") for row in failed],
        )
        for row in failed:
            is_pytest = _is_suite_vs_base_row(row)
            command = str(row.get("declared_command") or row.get("command") or "")
            if not command:
                raise WorkspaceError(
                    "baseline_pytest_command_missing"
                    if is_pytest
                    else "baseline_mypy_command_missing"
                )
            try:
                baseline_rows = run_validations(
                    baseline_workspace, [command], **route_resolver(route_metadata)
                )
            except ValidationRunError as exc:
                baseline_rows = exc.results
            try:
                _compare_baseline_row(
                    row, baseline_rows, is_pytest, workspace.base_oid
                )
            except WorkspaceError as exc:
                _record_baseline_refusal(
                    row, baseline_rows, is_pytest, workspace.base_oid, str(exc)
                )
                raise
        return candidate
    finally:
        if baseline_workspace is not None:
            cleanup_workspace(
                baseline_workspace.repo,
                baseline_workspace.path,
                baseline_workspace.home,
                background=True,
            )


def _stamp_signatures(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    # NF-2026-01671: every failed row carries its sandbox-signature evidence
    # (``{}`` for none) before any ValidationRunError leaves; the verdict and
    # every other key are untouched.  A classifier fault stamps ``{}`` on its
    # own row, so it can never replace the measured ValidationRunError.
    for row in rows:
        try:
            evidence = validation_runner.validation_environment_signature_evidence(row)
        except Exception:  # noqa: BLE001 -- evidence must never change a terminal
            evidence = {}
        row.update(evidence)
    return rows


def _union2_worktree_exists(root: Path, recorded: str) -> bool:
    """Map a union2_*/worktree/<tail> sibling checkout path onto ``root``."""
    rest = validation_inputs.union2_worktree_tail(recorded)
    if rest is None:
        return False
    candidate = root.joinpath(*rest)
    try:
        candidate.relative_to(root)
    except ValueError:
        return False
    return candidate.exists()


def _hydrate_ignored_inputs(
    repo: str | os.PathLike[str], tree: Path, rows: Sequence[Mapping[str, Any]]
) -> list[str]:
    """NF-2026-03289: copy the gitignored canonical files failed rows name into ``tree``.

    The files come from the canonical repository, never from the candidate, and
    are remembered so later trees carry them from the start.  Any error keeps
    the first rows: nothing stays copied and ``[]`` is returned.
    """
    copied: list[str] = []
    try:
        paths = validation_inputs.missing_ignored_inputs(repo, tree, rows)
        for relative in paths:
            _worker_workspace._overlay_regular_path(Path(repo), tree, relative)
            copied.append(relative)
    except Exception:  # noqa: BLE001 - the first rows stand
        for relative in copied:
            try:
                (tree / relative).unlink(missing_ok=True)
            except OSError:
                pass
        return []
    try:
        validation_inputs.remember_inputs(repo, copied)
    except Exception:  # noqa: BLE001 - the learned file is a cache; the rerun still goes
        pass
    return copied


def _workspace_path_exists(workspace: WorkerWorkspace, recorded: str) -> bool:
    """Whether ``recorded`` names an existing path inside this worktree."""
    root = Path(workspace.path)
    path = Path(recorded)
    if not path.is_absolute():
        if PureWindowsPath(recorded).is_absolute():
            return _union2_worktree_exists(root, recorded)
        path = root / path
    if ".." in path.parts:
        return False
    try:
        path.relative_to(root)
    except ValueError:
        return _union2_worktree_exists(root, recorded)
    return path.exists()


def _output_tail_sha256(row: Mapping[str, Any]) -> str:
    payload = json.dumps(
        [str(row.get("stdout_tail") or ""), str(row.get("stderr_tail") or "")],
        ensure_ascii=False,
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _xdist_collection_replay(
    workspace: WorkerWorkspace,
    commands: list[str],
    rows: list[dict[str, Any]],
    route: Mapping[str, Any],
    *,
    run_validations: ValidationRunner,
) -> tuple[list[dict[str, Any]], bool] | None:
    """NF-2026-01794: re-run once, with ``-n 0``, only the rows whose failure is
    an xdist collection divergence; ``None`` when no row carries it.

    Returns the merged rows (each replayed row in its declared slot, keeping
    the card's ``declared_command``) and whether the whole batch now passes.
    The replayed rows are never examined for another replay.
    """
    plan: list[tuple[int, str]] = []
    for index, (command, row) in enumerate(zip(commands, rows, strict=True)):
        signature = validation_runner.xdist_collection_replay_signature(
            command,
            row,
            path_exists=lambda recorded: _workspace_path_exists(workspace, recorded),
        )
        if signature is not None:
            plan.append((index, signature))
    if not plan:
        return None
    replay_commands = [
        validation_runner.xdist_sequential_replay_command(commands[index])
        for index, _signature in plan
    ]
    # Deliberately sequential (``-n 0``), the measured exception to the
    # parallelism policy: the flake IS the parallel collection, so a parallel
    # replay would re-measure the flake rather than the candidate.
    replay_passed = True
    try:
        replayed = run_validations(workspace, replay_commands, **route)
    except ValidationRunError as replay_exc:
        replay_passed = False
        replayed = replay_exc.results
    except WorkspaceError as replay_error:
        raise ValidationRunError(
            f"validation_failed:xdist_collection_replay_failed:{replay_error}", rows
        ) from replay_error
    replayed = [dict(row) for row in replayed]
    if len(replayed) != len(plan):
        raise ValidationRunError(
            "validation_failed:xdist_collection_replay_receipt_count_mismatch", rows
        )
    merged = [dict(row) for row in rows]
    for (index, signature), replay_command, row in zip(
        plan, replay_commands, replayed, strict=True
    ):
        original = rows[index]
        row["command"] = commands[index]
        row["declared_command"] = commands[index]
        row["xdist_collection_replay"] = {
            "attempt": 1,
            "signature": signature,
            "original_returncode": original.get("returncode"),
            "original_tail_sha256": _output_tail_sha256(original),
            "replay_command": replay_command,
        }
        merged[index] = row
    passed = replay_passed and (
        validation_runner.classify_validation_results(merged).state
        == validation_runner.VALIDATION_PASSED
    )
    return merged, passed


def run_declared_validations(
    workspace: WorkerWorkspace,
    authority: Mapping[str, Any],
    route_metadata: Mapping[str, Any],
    *,
    run_validations: ValidationRunner,
    route_resolver: RouteResolver,
    baseline_comparer: Callable[..., list[dict[str, Any]]],
) -> list[dict[str, Any]]:
    commands = declared_validation_commands(authority)
    if not commands:
        return []
    try:
        # NF-2026-02616: the one-baseline/one-delta performance rule guards
        # create, convert and amend; a card persisted before it still runs its
        # declared contract here, as the finalize gate does.
        _work_kind, roles = quality_evidence.normalize_behavioral_contract(
            authority.get("work_kind"),
            commands,
            authority.get("validation_roles"),
            enforce_performance_roles=False,
        )
    except ValueError as exc:
        raise WorkspaceError(str(exc)) from exc
    # NF-2026-01043: an accept retry narrows THIS run to the commands whose
    # recorded result is not reusable.  Roles are resolved on the full contract
    # first, so each executed row keeps exactly the role a full run gives it.
    commands, roles = _apply_declared_command_subset(commands, list(roles))

    # NF-2026-01030: the lane that produced a row travels ON the row, so the
    # manager reads a measurement rather than inferring one.  Empty outside
    # the host lane, which keeps every existing receipt row unchanged.
    lane_stamp = host_lane_receipt_stamp(route_metadata)

    def with_roles(rows: Iterable[Mapping[str, Any]]) -> list[dict[str, Any]]:
        materialized = [dict(row) for row in rows]
        if len(materialized) != len(roles):
            raise WorkspaceError("validation_receipt_count_mismatch")
        for row, role in zip(materialized, roles, strict=True):
            row["behavioral_role"] = role
            row.update(lane_stamp)
        return materialized

    route = route_resolver(route_metadata)
    # NF-2026-03187: only THIS candidate call may hand finished rows to the store;
    # the baseline comparer, capability replay and xdist replay never get it.
    sink = _DECLARED_ROW_SINK.get()
    if sink is not None:
        _DECLARED_ROW_SINK.set(None)

    def on_row(index: int, row: dict[str, Any]) -> None:
        try:
            if sink is not None:
                sink(index, {**row, "behavioral_role": roles[index], **lane_stamp})
        except Exception:  # noqa: BLE001 -- the best-effort store never fails a run
            return

    try:
        with candidate_entries(route_metadata.get("request_id")):  # NF-2026-02097
            results = run_validations(
                workspace, commands, **route, **({"on_row": on_row} if sink is not None else {})
            )
    except ValidationRunError as exc:
        rows = _stamp_signatures(with_roles(exc.results))
        if isinstance(exc, ValidationEnvironmentBlocked):
            decision = validation_runner.plan_validation_capability_replay(
                commands,
                rows,
                backend=str(route.get("backend") or ""),
                already_replayed=bool(route_metadata.get("validation_capability_replayed")),
            )
            if not decision.replay or decision.profile is None:
                exc.results = rows
                if decision.reason.startswith("compatible_validation_lane_unavailable"):
                    raise ValidationEnvironmentBlocked(
                        f"validation_environment_blocked:{decision.reason}",
                        rows,
                        restriction=decision.reason,
                    ) from exc
                raise
            recorded_workspace = route_metadata.get("workspace")
            recorded_workspace = (
                recorded_workspace if isinstance(recorded_workspace, Mapping) else {}
            )
            if (
                str(route_metadata.get("request_id") or "") != workspace.request_id
                or str(recorded_workspace.get("request_id") or "") != workspace.request_id
                or str(recorded_workspace.get("path") or "") != str(workspace.path)
                or str(recorded_workspace.get("repo") or "") != str(workspace.repo)
            ):
                raise ValidationRunError(
                    "validation_failed:validation_capability_replay_identity_mismatch",
                    rows,
                ) from exc
            replay_identity = (
                workspace.request_id,
                str(workspace.path),
                str(workspace.repo),
            )
            with _VALIDATION_REPLAY_LOCK:
                if replay_identity in _VALIDATION_REPLAYS_IN_FLIGHT:
                    restriction = "validation_capability_replay_in_flight"
                    raise ValidationEnvironmentBlocked(
                        f"validation_environment_blocked:{restriction}",
                        rows,
                        restriction=restriction,
                        restrictions=(restriction,),
                    ) from exc
                _VALIDATION_REPLAYS_IN_FLIGHT.add(replay_identity)
            try:
                replay_route = dict(route)
                replay_route["outer_validation_authority"] = True
                try:
                    replayed = run_validations(workspace, commands, **replay_route)
                except ValidationRunError as replay_exc:
                    replay_rows = _stamp_signatures(with_roles(replay_exc.results))
                    for row in replay_rows:
                        row["validation_capability_replay"] = {
                            "attempt": 1,
                            "backend": decision.profile.backend,
                            "profile": decision.profile.profile,
                            "capabilities": list(decision.profile.capabilities),
                            "original_denial": rows,
                            "request_identity": {
                                "request_id": str(route_metadata.get("request_id") or ""),
                                "task_id": str(route_metadata.get("task_id") or ""),
                                "workspace": str(workspace.path),
                                "repository": str(workspace.repo),
                            },
                        }
                    replay_exc.results = replay_rows
                    raise
                results = with_roles(replayed)
                for row in results:
                    row["validation_capability_replay"] = {
                        "attempt": 1,
                        "backend": decision.profile.backend,
                        "profile": decision.profile.profile,
                        "capabilities": list(decision.profile.capabilities),
                        "original_denial": rows,
                        "request_identity": {
                            "request_id": str(route_metadata.get("request_id") or ""),
                            "task_id": str(route_metadata.get("task_id") or ""),
                            "workspace": str(workspace.path),
                            "repository": str(workspace.repo),
                        },
                    }
                return results
            finally:
                with _VALIDATION_REPLAY_LOCK:
                    _VALIDATION_REPLAYS_IN_FLIGHT.discard(replay_identity)
        # NF-2026-01794: a plain failure whose pytest row carries the xdist
        # collection-divergence signature is re-measured ONCE, only for those
        # commands; the verdict is the replay's.  Anything else is untouched.
        replay = _xdist_collection_replay(
            workspace, commands, rows, route, run_validations=run_validations
        )
        if replay is not None:
            rows, replay_passed = replay
            rows = with_roles(rows)
            if replay_passed:
                return rows
            rows = _stamp_signatures(rows)
            exc.results = rows
        try:
            return baseline_comparer(workspace, authority, route_metadata, rows)
        except WorkspaceError as baseline_exc:
            raise ValidationRunError(
                f"{exc}:baseline_comparison_failed:{baseline_exc}", rows
            ) from baseline_exc
    return with_roles(results)


def _file_sha256_or_deleted(path: Path) -> str:
    if not path.is_symlink() and not path.exists():
        return "deleted"
    if path.is_symlink() or not path.is_file():
        raise WorkspaceError(f"tree_identity_not_regular_file:{path.name}")
    return hashlib.sha256(path.read_bytes()).hexdigest()


# NF-2026-02062: which anchor a tree identity used.  ``exact_head`` binds the
# canonical HEAD oid (any HEAD move misses); ``closure_unchanged`` binds the
# content of the validation closure instead, so a HEAD that moved only outside
# that closure still matches.
EXACT_HEAD_KEY = "exact_head"
CLOSURE_KEY = "closure_unchanged"


class TreeIdentity(str):
    """A tree-identity digest that also says how it was keyed.

    Equal to, and hashed as, the plain digest string; ``closure`` is the path set
    the digest covered (empty under ``exact_head``).
    """

    key: str = EXACT_HEAD_KEY
    head_oid: str | None = None
    closure: frozenset[str] = frozenset()
    # NF-2026-02517: the digest of every identity input except the uncommitted
    # canonical delta; a receipt-reuse decision may waive only that one input.
    stable: str | None = None

    def __new__(
        cls,
        digest: str,
        *,
        key: str,
        head_oid: str | None,
        closure: Iterable[str] = (),
        stable: str | None = None,
    ) -> "TreeIdentity":
        self = super().__new__(cls, digest)
        self.key = key
        self.head_oid = head_oid
        self.closure = frozenset(closure)
        self.stable = stable
        return self


def validation_closure_paths(
    repo: Path, authority: Mapping[str, Any], allowed_writes: Iterable[str]
) -> frozenset[str] | None:
    """Every path the validation closure names, or ``None`` when underivable.

    The path set comes only from ``worker_workspace._declared_workspace_seed_closure``.
    An error or an empty closure is ``None``. NF-2026-02517: shared by the
    closure-content identity below and ``accept_revalidation``.
    """

    try:
        _live, _support, seeded = _worker_workspace._declared_workspace_seed_closure(
            Path(repo), authority, tuple(allowed_writes)
        )
        paths = frozenset(str(relative) for relative in seeded)
    except Exception:  # noqa: BLE001 -- an underivable closure is None, never empty
        return None
    return paths or None


def _validation_closure_content(
    workspace: WorkerWorkspace,
    authority: Mapping[str, Any],
    candidate_hashes: Mapping[str, str],
) -> dict[str, str] | None:
    """Content digest of every path the validation closure names, or ``None``.

    The path set is :func:`validation_closure_paths`. Anything underivable (an
    error, an empty closure, a non-regular file) is ``None``, which the caller
    answers with the exact-HEAD identity.
    """

    try:
        repo = workspace.repo
        paths = validation_closure_paths(repo, authority, workspace.allowed_writes)
        if paths is None:
            return None
        return {
            relative: (
                candidate_hashes[relative]
                if relative in candidate_hashes
                else _file_sha256_or_deleted(repo / relative)
            )
            for relative in sorted(paths)
        }
    except Exception:  # noqa: BLE001 -- an underivable closure falls back to exact_head
        return None


_OID = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")


def _identity_record_fields(identity: Any) -> dict[str, Any]:
    """The key facts a freshly recorded snapshot carries (nothing has moved yet)."""

    if identity is None:
        return {
            "tree_identity_key": None,
            "tree_identity_head_oid": None,
            "moved_paths_outside_closure": None,
        }
    stable = getattr(identity, "stable", None)
    return {
        "tree_identity_key": getattr(identity, "key", EXACT_HEAD_KEY),
        "tree_identity_head_oid": getattr(identity, "head_oid", None),
        "moved_paths_outside_closure": 0,
        # NF-2026-02517: only a snapshot carrying this may be reused by decision.
        **({"tree_identity_stable_sha256": stable} if isinstance(stable, str) else {}),
    }


def committed_delta_paths(
    repo: Path, from_oid: Any, to_oid: Any, *, added_only: bool = False
) -> frozenset[str] | None:
    """Repo-relative paths that differ between two commits; ``None`` if unknown.

    Both oids must be full hex object names: a persisted non-hex value must never
    reach git's argv as an option. ``added_only`` keeps the paths ``to_oid`` added.
    NF-2026-02517: the one ``git diff`` both this module and ``accept_revalidation`` use.
    """

    if not (
        isinstance(from_oid, str)
        and isinstance(to_oid, str)
        and _OID.fullmatch(from_oid)
        and _OID.fullmatch(to_oid)
    ):
        return None
    argv = ["git", "diff", "--name-only", "--no-renames", "-z"]
    if added_only:
        argv.append("--diff-filter=A")
    try:
        result = _worker_workspace._run([*argv, from_oid, to_oid], cwd=repo)
        if result.returncode != 0:
            return None
        return frozenset(
            _worker_workspace._relative_repo_path(value)
            for value in result.stdout.split("\x00")
            if value
        )
    except Exception:  # noqa: BLE001 -- unknown is None, never an empty delta
        return None


def _moved_outside_closure(
    repo: Path, recorded_head: str, current_head: str, closure: frozenset[str]
) -> int | None:
    """Paths that differ between two HEADs and are not in the closure; ``None`` if unknown."""

    moved = committed_delta_paths(repo, recorded_head, current_head)
    return None if moved is None else len(moved - closure)


def _reuse_key_receipt(
    identity: Any, recorded: Mapping[str, Any], workspace: WorkerWorkspace
) -> dict[str, Any]:
    """Which key matched a reuse, whether HEAD moved, and how many moved paths fell outside."""

    key = getattr(identity, "key", EXACT_HEAD_KEY)
    if key != CLOSURE_KEY:
        # The exact-HEAD digest equals the recorded one only at the same HEAD.
        return {
            "tree_identity_key": key,
            "moved_paths_outside_closure": 0,
            "tree_identity_head_moved": False,
        }
    current = getattr(identity, "head_oid", None)
    recorded_head = recorded.get("tree_identity_head_oid")
    moved: int | None = None
    head_moved: bool | None = None
    if current and isinstance(recorded_head, str) and recorded_head:
        head_moved = current != recorded_head
        moved = (
            _moved_outside_closure(
                workspace.repo, recorded_head, current, identity.closure
            )
            if head_moved
            else 0
        )
    return {
        "tree_identity_key": key,
        "moved_paths_outside_closure": moved,
        "tree_identity_head_moved": head_moved,
    }


def _identity_receipt(snapshot: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "key": snapshot.get("tree_identity_key"),
        "moved_paths_outside_closure": snapshot.get("moved_paths_outside_closure"),
        "head_moved": snapshot.get("tree_identity_head_moved"),
    }


def combined_tree_identity(
    workspace: WorkerWorkspace,
    authority: Mapping[str, Any],
    route_metadata: Mapping[str, Any],
    candidate_changed_paths: Iterable[str],
    *,
    route_resolver: RouteResolver,
) -> TreeIdentity | None:
    """Digest every input of the combined-tree validation without building it.

    The tree is anchored by the content of the validation closure when that
    closure can be derived, else by the exact canonical HEAD oid
    (NF-2026-02062).  ``None`` on any failure, so a caller always falls toward
    running.
    """

    try:
        from .dependency_trees import install_identity
        from .promotion_merge import plan_merges

        repo = workspace.repo
        candidate = sorted(
            {_worker_workspace._relative_repo_path(value) for value in candidate_changed_paths}
        )
        candidate_set = set(candidate)
        head = _worker_workspace._run(["git", "rev-parse", "HEAD"], cwd=repo)
        if head.returncode != 0:
            return None
        head_oid = head.stdout.strip()
        canonical_delta = {
            relative: _file_sha256_or_deleted(repo / relative)
            for relative in _worker_workspace._canonical_worktree_delta_paths(repo)
            if relative not in candidate_set
        }
        merges = plan_merges(workspace, candidate)
        candidate_hashes = {
            relative: (
                hashlib.sha256(merges[relative]).hexdigest()
                if relative in merges
                else _file_sha256_or_deleted(workspace.path / relative)
            )
            for relative in candidate
        }
        closure_content = _validation_closure_content(
            workspace, authority, candidate_hashes
        )
        if closure_content is None:
            key, anchor = EXACT_HEAD_KEY, {"head_oid": head_oid}
        else:
            key, anchor = CLOSURE_KEY, {"closure": closure_content}
        payload = {
            "identity_key": key,
            **anchor,
            "canonical_delta": canonical_delta,
            "candidate": candidate_hashes,
            "commands": declared_validation_commands(authority),
            "toolchain_receipt": authority.get(
                _toolchain_authority.RECEIPT_CARD_KEY
            ),
            "route": route_resolver(route_metadata),
            "python_executable": sys.executable,
            "python_version": sys.version,
        }
        installs = install_identity(repo)
        if installs:  # NF-2026-03088: the tree links these installs
            payload["dependency_installs"] = installs
        blob = json.dumps(
            payload, sort_keys=True, separators=(",", ":"), default=str
        )
        # NF-2026-02517: every input but the uncommitted canonical delta, and only
        # under the closure key (an exact-HEAD anchor moves with any drift).
        stable_blob = json.dumps(
            {name: value for name, value in payload.items() if name != "canonical_delta"},
            sort_keys=True, separators=(",", ":"), default=str,
        )
        return TreeIdentity(
            hashlib.sha256(blob.encode("utf-8")).hexdigest(),
            key=key,
            head_oid=head_oid,
            closure=closure_content or (),
            stable=(
                hashlib.sha256(stable_blob.encode("utf-8")).hexdigest()
                if key == CLOSURE_KEY
                else None
            ),
        )
    except Exception:  # noqa: BLE001 -- any doubt means "run the validations"
        return None


# NF-2026-03014: a declared run that did not reuse a finalizer receipt names why, on
# the ``full_validation_snapshot`` record next to ``reused`` (True when it did).
REUSE_REFUSAL_KEY = "reuse_refusal_reason"


def _refused(refusal: list[str] | None, reason: str) -> None:
    """Record why a finalizer receipt cannot stand in for the declared run; always ``None``.

    NF-2026-03014: the one place a refusal is named, so a run that was not reused
    always carries a reason (:data:`REUSE_REFUSAL_KEY`).
    """

    if refusal is not None:
        refusal.append(reason)
    return None


def _passing_finalizer_rows(
    reuse: Mapping[str, Any] | None,
    *,
    workspace: WorkerWorkspace,
    command_count: int,
    refusal: list[str] | None = None,
) -> tuple[Mapping[str, Any], list[Mapping[str, Any]]] | None:
    """This request's recorded snapshot and its rows, when every row is there and passed."""

    if not isinstance(reuse, Mapping):
        return _refused(refusal, "no_reuse_candidate")
    recorded = reuse.get("full_validation_snapshot")
    rows = reuse.get("validations")
    if not isinstance(recorded, Mapping) or not isinstance(rows, (list, tuple)):
        return _refused(refusal, "no_finalizer_receipt")
    if recorded.get("request_id") != workspace.request_id:
        return _refused(refusal, "finalizer_receipt_other_request")
    if recorded.get("source_base_oid") != workspace.base_oid:
        return _refused(refusal, "finalizer_receipt_other_base")
    if recorded.get("validations_all_passed") is not True:
        return _refused(refusal, "finalizer_validations_not_all_passed")
    if not rows or len(rows) != command_count:
        return _refused(
            refusal, f"finalizer_row_count_mismatch:{len(rows)}!={command_count}"
        )
    for row in rows:
        if (
            not isinstance(row, Mapping)
            or isinstance(row.get("returncode"), bool)
            or validation_runner._is_failing_row(row)
        ):
            return _refused(refusal, "finalizer_row_not_passing")
    return recorded, list(rows)


def _reusable_finalizer_rows(
    reuse: Mapping[str, Any] | None,
    *,
    identity: str | None,
    workspace: WorkerWorkspace,
    command_count: int,
    refusal: list[str] | None = None,
) -> tuple[list[dict[str, Any]], dict[str, Any]] | None:
    # NF-2026-03014: ``refusal`` receives the one named reason when this returns None.
    if not isinstance(reuse, Mapping):
        return _refused(refusal, "no_reuse_candidate")
    if identity is None:
        return _refused(refusal, "tree_identity_unavailable")
    passing = _passing_finalizer_rows(
        reuse, workspace=workspace, command_count=command_count, refusal=refusal
    )
    if passing is None:
        return None
    recorded, rows = passing
    decided = recorded.get("tree_identity_sha256") != identity
    if decided and not _receipt_decision_covers(reuse, recorded, identity, workspace):
        return _refused(refusal, "tree_identity_differs_without_covering_decision")
    source = reuse.get("reused_from")
    named = source if source in _NAMED_REUSE_SOURCES else "finalization"
    # Rows the worker produced say so in terminal evidence and the review packet.
    stamp = {"reused_from": named} if named == WORKER_VALIDATION_RUN_REUSE_SOURCE else {}
    receipt = _reuse_key_receipt(identity, recorded, workspace)
    if decided and receipt.get("tree_identity_head_moved") is not True:
        # NF-2026-02517: the decision waived the uncommitted canonical delta, so the
        # tree did move: never "head not moved", which would let accept reuse the
        # finalizer's neighbour record whole instead of the closure/partial checks.
        receipt["tree_identity_head_moved"] = None
    return [{**dict(row), **stamp} for row in rows], {
        **recorded,
        "reused": True,
        "reused_from": named,
        **receipt,
        **({"revalidation_reuse": True} if decided else {}),
    }


def _receipt_decision_covers(
    reuse: Mapping[str, Any],
    recorded: Mapping[str, Any],
    identity: Any,
    workspace: WorkerWorkspace,
) -> bool:
    """NF-2026-02517: may an accept ``reuse_receipt`` decision stand in for the digest?

    Only the uncommitted canonical delta may differ: the decision must name this
    request, its base and the very HEAD ``identity`` was measured at, both sides
    must be closure-keyed, and the drift-independent digest must match exactly.
    A snapshot recorded without that digest is never covered.
    """

    from .accept_revalidation import DECISION_KEY, MODE_REUSE_RECEIPT

    decision = reuse.get(DECISION_KEY)
    if not isinstance(decision, Mapping):
        return False
    head = getattr(identity, "head_oid", None)
    stable = getattr(identity, "stable", None)
    return bool(
        decision.get("mode") == MODE_REUSE_RECEIPT
        and decision.get("request_id") == workspace.request_id
        and decision.get("base") == workspace.base_oid
        and isinstance(head, str)
        and _OID.fullmatch(head)
        and decision.get("head") == head
        and getattr(identity, "key", None) == CLOSURE_KEY
        and recorded.get("tree_identity_key") == CLOSURE_KEY
        and isinstance(stable, str)
        and recorded.get("tree_identity_stable_sha256") == stable
    )


def run_full_snapshot_validations(
    workspace: WorkerWorkspace,
    authority: Mapping[str, Any],
    route_metadata: Mapping[str, Any],
    candidate_changed_paths: Iterable[str],
    *,
    create_snapshot: CombinedWorkspaceFactory,
    cleanup_workspace: WorkspaceCleanup,
    run_validations: ValidationRunner,
    route_resolver: RouteResolver,
    baseline_comparer: Callable[..., list[dict[str, Any]]],
    reuse: Mapping[str, Any] | None = None,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Run validation against the complete canonical-plus-candidate snapshot."""

    candidate = sorted({str(value) for value in candidate_changed_paths})
    if not candidate:
        raise WorkspaceError("full_snapshot_candidate_empty")
    commands = declared_validation_commands(authority)
    if not commands:
        return [], {
            "schema_id": "aiworkhub.full_validation_snapshot.v1",
            "applicable": False,
            "reason": "no_declared_validations",
            "request_id": workspace.request_id,
            "repo": str(workspace.repo),
            "source_base_oid": workspace.base_oid,
            "candidate_changed_paths": candidate,
        }
    # NF-2026-02479: building the combined tree is ``materializing``, judged by
    # its progress stamps; the per-command deadline starts at ``validating``.
    _finalize_dispatch.note_materializing(len(commands))
    materialize_started = time.monotonic()
    identity = combined_tree_identity(
        workspace,
        authority,
        route_metadata,
        candidate,
        route_resolver=route_resolver,
    )
    refusal: list[str] = []
    reused = _reusable_finalizer_rows(
        reuse,
        identity=identity,
        workspace=workspace,
        command_count=len(commands),
        refusal=refusal,
    )
    if reused is not None:
        # A reuse hit builds nothing: leave ``materializing`` exactly as a fresh
        # run does, so the finalizer work after it is judged as ``validating``.
        _finalize_dispatch.note_validating(len(commands))
        return reused
    snapshot, combined_tree = create_snapshot(workspace, authority, candidate)
    materialize_ms = int((time.monotonic() - materialize_started) * 1000)
    try:
        _finalize_dispatch.note_validating(len(commands))
        commands_started = time.monotonic()

        # NF-2026-02952: a sparse combined tree whose run misses a tracked input is
        # expanded to full once and the same run repeats; the note joins the record.
        tree_notes: dict[str, Any] = {}

        # NF-2026-03289: gitignored canonical files a failed row named, copied in
        # once; a non-empty list also keeps this run's rows out of the row store.
        hydrated: list[str] = []

        def run_all() -> list[dict[str, Any]]:
            from . import worker_materialize, worker_workspace as _ww

            snapshot_path = getattr(snapshot, "path", None)

            def attempt() -> list[dict[str, Any]]:
                return run_declared_validations(
                    snapshot,
                    authority,
                    route_metadata,
                    run_validations=run_validations,
                    route_resolver=route_resolver,
                    baseline_comparer=baseline_comparer,
                )

            failure: Exception | None = None
            rows: list[dict[str, Any]] = []
            try:
                rows = worker_materialize.rerun_full_on_missing_input(
                    Path(snapshot_path) if snapshot_path is not None else None,
                    workspace.repo,
                    attempt,
                    run=_ww._run,
                    timeout=_ww.WORKTREE_CREATE_TIMEOUT_SECONDS,
                    failure=lambda detail: WorkspaceError(
                        "full_snapshot_tree_full_expansion_failed:" + detail[-300:]
                    ),
                    record=tree_notes,
                )
            except Exception as exc:  # noqa: BLE001 - re-raised below unless hydrated
                failure = exc
            if snapshot_path is not None and not hydrated:
                first_rows: Any = rows if failure is None else getattr(failure, "results", None)
                copied = (
                    []
                    if isinstance(failure, ValidationEnvironmentBlocked)
                    else _hydrate_ignored_inputs(
                        workspace.repo,
                        Path(snapshot_path),
                        first_rows if isinstance(first_rows, (list, tuple)) else [],
                    )
                )
                if copied:
                    hydrated.extend(copied)
                    tree_notes["validation_inputs_hydrated"] = list(copied)
                    # The one repeat: its rows, pass or fail, are the outcome.
                    return attempt()
            if failure is not None:
                raise failure
            return rows

        # NF-2026-03187: the accept's signed row store; an unknown input or a
        # missing signing key means every row runs and nothing is stored.
        validations = _run_declared_incrementally(
            workspace,
            authority,
            route_metadata,
            commands,
            _accept_reuse_inputs(
                workspace,
                authority,
                route_metadata,
                candidate,
                identity=identity,
                snapshot_base_oid=snapshot.base_oid,
                route_resolver=route_resolver,
            ),
            run_all,
            hydrated,
        )
        commands_ms = int((time.monotonic() - commands_started) * 1000)
        all_passed = not any(validation_runner._is_failing_row(row) for row in validations)
        record: dict[str, Any] = {
            "schema_id": "aiworkhub.full_validation_snapshot.v1",
            "request_id": workspace.request_id,
            "repo": str(workspace.repo),
            "source_base_oid": workspace.base_oid,
            "snapshot_base_oid": snapshot.base_oid,
            "combined_tree": combined_tree,
            "tree_identity_sha256": None if identity is None else str(identity),
            **_identity_record_fields(identity),
            "validations_all_passed": all_passed,
            # NF-2026-02479: where the finalization time went.
            "materialize_ms": materialize_ms,
            "commands_ms": commands_ms,
            # NF-2026-03014: this run executed, so it says why no receipt stood in for it.
            REUSE_REFUSAL_KEY: "; ".join(refusal) or "reuse_refused_without_reason",
            **tree_notes,  # NF-2026-02952: validation_tree_expanded_full, when it happened
        }
        if all_passed:  # NF-2026-02069: neighbours on this sealed tree
            from . import accept_neighbour_tests

            neighbours = accept_neighbour_tests.run_finalization_neighbours(
                workspace.repo, candidate, authority, commands, workspace=snapshot,
                candidate_root=snapshot.path,
                request_id=workspace.request_id,
                route_metadata=route_metadata, run=lambda ws, auth, meta: (
                    run_declared_validations(
                        ws, auth, meta, run_validations=run_validations,
                        route_resolver=route_resolver, baseline_comparer=baseline_comparer,
                    )
                ),
            )
            if neighbours is not None:
                # NF-2026-02062: under the closure key accept may reuse this evidence
                # across a moved HEAD only if the closure digest covered every test file.
                # NF-2026-02667: a node id (file::test) is covered by its file part.
                closure = getattr(identity, "closure", frozenset())
                neighbours["closure_covers_selected"] = bool(closure) and all(
                    str(test).split("::", 1)[0] in closure
                    for test in neighbours.get("selected") or ()
                )
                record["neighbour_tests"] = neighbours
                # NF-2026-02436: a red run stops the card here, on the route a failing
                # declared validation of the same kind takes -- never at review_ready.
                refusal = accept_neighbour_tests.finalization_neighbour_refusal(
                    neighbours, validations
                )
                if refusal is not None:
                    raise refusal
        return validations, record
    except WorkspaceError as exc:
        _tag_validated_base(exc, snapshot)  # NF-2026-03400: the HEAD these rows ran on
        raise
    finally:
        cleanup_workspace(snapshot.repo, snapshot.path, snapshot.home, background=True)


# --- NF-2026-01043: digest-keyed reuse of passing accept-time rows ----------
#
# A retried accept used to re-execute every declared command although only one
# had failed.  Each accept-time row is now recorded under a digest of every
# input that could change its verdict: the exact command string, the candidate
# changed-path hashes, the canonical base / combined-tree identity and the
# validation environment.  A later accept for the same task returns a row
# whose digest matches AND whose recorded result passed, marked ``reused``;
# everything else -- failed, changed, unknown, unreadable -- is executed.
ACCEPT_VALIDATION_REUSE_SCHEMA_ID = "aiworkhub.accept_validation_reuse.v1"
ACCEPT_VALIDATION_REUSE_DIRNAME = "accept_validation_reuse"
# One small JSON per task.  A record over this bound is never written (and an
# oversized one is never read), so the next accept falls back to running all.
ACCEPT_VALIDATION_REUSE_MAX_BYTES = 512 * 1024
_REUSE_ROW_MARKERS = (
    "reused",
    "reused_from_digest",
    # Old stored rows may still carry these (NF-2026-02586, since removed); the
    # row is stored as a plain row without them.
    "semantic_reuse",
    "semantic_selector_digest",
)
_SHA256_HEX = re.compile(r"[0-9a-f]{64}")
# Set only around the accept's own ``run_declared`` call and consumed by the
# first ``run_declared_validations`` it reaches; ``(index, command)`` pairs
# into the full declared contract.
_DECLARED_COMMAND_SUBSET: ContextVar[tuple[tuple[int, str], ...] | None] = ContextVar(
    "aiworkhub_declared_command_subset", default=None
)
# NF-2026-03187: the row sink of the same run, consumed by the first (candidate)
# ``run_validations`` call only -- never the baseline comparer's or a replay's.
_DECLARED_ROW_SINK: ContextVar[Callable[[int, dict[str, Any]], None] | None] = ContextVar(
    "aiworkhub_declared_row_sink", default=None
)


def _apply_declared_command_subset(
    commands: list[str], roles: list[Any]
) -> tuple[list[str], list[Any]]:
    """Narrow one declared run to the accept's pending commands, else run all."""

    subset = _DECLARED_COMMAND_SUBSET.get()
    if subset is None:
        return commands, roles
    _DECLARED_COMMAND_SUBSET.set(None)
    if (
        not subset
        or len(roles) != len(commands)
        or any(
            not 0 <= index < len(commands) or commands[index] != command
            for index, command in subset
        )
    ):
        # A narrowing that does not line up with this contract runs it whole.
        return commands, roles
    return (
        [commands[index] for index, _command in subset],
        [roles[index] for index, _command in subset],
    )


def _confined_candidate_path(root: Path, relative: str) -> Path | None:
    """``root / relative`` only for a plain in-workspace path; else ``None``."""

    text = str(relative)
    windows, posix = PureWindowsPath(text), PurePosixPath(text)
    if (
        not text
        or windows.is_absolute()
        or posix.is_absolute()
        or windows.drive
        or windows.root
        or ".." in windows.parts
    ):
        return None
    target = root / text
    if _is_link(target):
        return None
    try:
        if not target.resolve().is_relative_to(root):
            return None
    except (OSError, ValueError):
        return None
    return target


def _accept_reuse_inputs(
    workspace: WorkerWorkspace,
    authority: Mapping[str, Any],
    route_metadata: Mapping[str, Any],
    candidate: list[str],
    *,
    identity: Any,
    snapshot_base_oid: str,
    route_resolver: RouteResolver,
) -> dict[str, Any] | None:
    """Every non-command input of an accept-time row, or ``None`` when unknown."""

    base = str(snapshot_base_oid or "").strip()
    if identity is None or not base or not candidate:
        return None
    try:
        root = Path(workspace.path).resolve()
        candidate_hashes: dict[str, str] = {}
        for relative in sorted(candidate):
            target = _confined_candidate_path(root, relative)
            if target is None:
                return None  # one unconfined path voids reuse: run everything
            candidate_hashes[relative] = _file_sha256_or_deleted(target)
        return {
            "schema_id": ACCEPT_VALIDATION_REUSE_SCHEMA_ID,
            "candidate": candidate_hashes,
            "snapshot_base_oid": base,
            "tree_identity_sha256": str(identity),
            "route": route_resolver(route_metadata),
            "validation_lane": str(route_metadata.get("validation_lane") or ""),
            "toolchain_receipt": authority.get(_toolchain_authority.RECEIPT_CARD_KEY),
            "work_kind": authority.get("work_kind"),
            "validation_roles": authority.get("validation_roles"),
            "python_executable": sys.executable,
            "python_version": sys.version,
        }
    except Exception:  # noqa: BLE001 -- an unknown input means "run the command"
        return None


def _accept_row_digest(command: str, inputs: Mapping[str, Any]) -> str:
    blob = json.dumps(
        {"command": command, "inputs": inputs},
        sort_keys=True,
        separators=(",", ":"),
        default=str,
    )
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def accept_validation_reuse_record_path(
    workspace: WorkerWorkspace, route_metadata: Mapping[str, Any]
) -> tuple[Path, str] | None:
    """``(path, key)`` of the task's reuse record, or ``None`` when unkeyed."""

    from .repository_state import HUB_DIRNAME

    key = str(route_metadata.get("task_id") or "").strip() or str(
        getattr(workspace, "request_id", "") or ""
    ).strip()
    repo = getattr(workspace, "repo", None)
    if not key or repo is None:
        return None
    name = hashlib.sha256(key.encode("utf-8")).hexdigest()[:32]
    return (
        Path(repo) / HUB_DIRNAME / "runtime" / ACCEPT_VALIDATION_REUSE_DIRNAME
        / f"{name}.json",
        key,
    )


def accept_validation_reuse_key_path(route_metadata: Mapping[str, Any]) -> Path | None:
    """The coordinator's server-private audit HMAC key for this request, if declared.

    The same key ``worker_validation_reuse`` signs with; no key means no reuse.
    """

    worker = route_metadata.get("worker_mcp")
    if not isinstance(worker, Mapping):
        return None
    raw = str(worker.get("audit_hmac_key_path") or "").strip()
    return Path(raw) if raw else None


def _accept_reuse_location(
    workspace: WorkerWorkspace, route_metadata: Mapping[str, Any]
) -> tuple[Path, str, Path] | None:
    location = accept_validation_reuse_record_path(workspace, route_metadata)
    key_path = accept_validation_reuse_key_path(route_metadata)
    if location is None or key_path is None:
        return None
    return location[0], location[1], key_path


def _accept_row_passed(row: Any) -> bool:
    return isinstance(row, Mapping) and not validation_runner._is_failing_row(row)


def _load_accept_reuse_rows(
    location: tuple[Path, str, Path] | None,
) -> dict[str, dict[str, Any]]:
    """Passing rows by digest; ``{}`` for a missing, unsigned, forged or corrupt record."""

    if location is None:
        return {}
    from . import worker_validation_reuse as signed

    path, key, key_path = location
    secret = signed._read_key(Path(key_path))
    raw = signed._read_bounded(path, ACCEPT_VALIDATION_REUSE_MAX_BYTES)
    if secret is None or raw is None:
        return {}
    try:
        envelope = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return {}
    if not isinstance(envelope, dict):
        return {}
    record = envelope.get("record")
    signature = envelope.get("hmac_sha256")
    if not isinstance(record, dict) or not isinstance(signature, str):
        return {}
    try:
        expected = hmac.new(secret, signed._canonical(record), hashlib.sha256).hexdigest()
    except (TypeError, ValueError):
        return {}
    if not hmac.compare_digest(expected, signature):
        return {}
    if (
        record.get("schema_id") != ACCEPT_VALIDATION_REUSE_SCHEMA_ID
        or record.get("key") != key
        or not isinstance(record.get("rows"), dict)
    ):
        return {}
    rows: dict[str, dict[str, Any]] = {}
    for digest, row in record["rows"].items():
        if (
            not isinstance(digest, str)
            or not _SHA256_HEX.fullmatch(digest)
            or not isinstance(row, dict)
            or not _accept_row_passed(row)
        ):
            return {}  # one doubtful entry voids the whole record
        rows[digest] = row
    return rows


def _is_link(path: Path) -> bool:
    try:
        is_junction = getattr(path, "is_junction", None)
        return path.is_symlink() or bool(is_junction and is_junction())
    except OSError:
        return True


def _accept_reuse_store_safe(path: Path) -> bool:
    """Refuse a store path whose record, directory or ``.gitignore`` is a link."""

    directory = path.parent
    runtime = directory.parent
    hub = runtime.parent
    repo = hub.parent
    if any(
        _is_link(candidate)
        for candidate in (hub, runtime, directory, path, directory / ".gitignore")
    ):
        return False
    try:
        real_repo = Path(os.path.realpath(repo))
        real_runtime = Path(os.path.realpath(runtime))
        expected_runtime = real_repo / hub.name / runtime.name
        if real_runtime != expected_runtime:
            return False
        if directory.exists():
            return Path(os.path.realpath(directory)) == real_runtime / directory.name
    except (OSError, ValueError):
        return False
    return True


def _write_private(path: Path, blob: bytes, *, exclusive: bool) -> None:
    flags = os.O_WRONLY | os.O_CREAT | (os.O_EXCL if exclusive else os.O_TRUNC)
    flags |= getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(path, flags, 0o600)
    with os.fdopen(fd, "wb") as handle:
        handle.write(blob)


def _store_accept_reuse_rows(
    location: tuple[Path, str, Path] | None,
    digests: list[str],
    rows: list[dict[str, Any]],
) -> None:
    """Replace the task's signed record with this run's passing rows (best effort)."""

    if location is None or len(digests) != len(rows):
        return
    from . import worker_validation_reuse as signed

    path, key, key_path = location
    passing = {
        digest: {k: v for k, v in row.items() if k not in _REUSE_ROW_MARKERS}
        for digest, row in zip(digests, rows, strict=True)
        if _accept_row_passed(row)
    }
    try:
        if not _accept_reuse_store_safe(path):
            return
        secret = signed._read_key(Path(key_path))
        if secret is None or not passing:
            path.unlink(missing_ok=True)
            return
        record = {
            "schema_id": ACCEPT_VALIDATION_REUSE_SCHEMA_ID,
            "key": key,
            "rows": passing,
        }
        blob = signed._canonical(signed.sign_record(record, secret))
        if len(blob) > ACCEPT_VALIDATION_REUSE_MAX_BYTES:
            path.unlink(missing_ok=True)
            return
        path.parent.mkdir(parents=True, exist_ok=True)
        if not _accept_reuse_store_safe(path):
            return
        # Runtime state, never canonical content: keep it out of every
        # combined-tree delta even in a repository that does not ignore it.
        ignore = path.parent / ".gitignore"
        if not ignore.exists():
            try:
                _write_private(ignore, b"*\n", exclusive=True)
            except FileExistsError:
                pass
        temporary = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
        try:
            _write_private(temporary, blob, exclusive=True)
            atomic_replace(temporary, path)
        finally:
            temporary.unlink(missing_ok=True)
    except (OSError, TypeError, ValueError):
        return


def _merge_accept_rows(
    commands: list[str],
    pending: list[int],
    reused: Mapping[int, dict[str, Any]],
    executed: Iterable[Mapping[str, Any]],
) -> list[dict[str, Any]] | None:
    """Full-contract rows from reused + executed rows; ``None`` when misaligned."""

    executed_rows = [dict(row) for row in executed]
    if len(executed_rows) == len(pending):
        merged: list[dict[str, Any] | None] = [None] * len(commands)
        for index, row in reused.items():
            merged[index] = row
        for index, row in zip(pending, executed_rows, strict=True):
            if "command" in row and row["command"] != commands[index]:
                return None
            merged[index] = row
        if any(row is None for row in merged):
            return None
        return [row for row in merged if row is not None]
    if len(executed_rows) == len(commands):
        # The runner ignored the narrowing and ran the whole contract.
        return executed_rows
    return None


def _run_declared_incrementally(
    workspace: WorkerWorkspace,
    authority: Mapping[str, Any],
    route_metadata: Mapping[str, Any],
    commands: list[str],
    inputs: Mapping[str, Any] | None,
    run_declared: Callable[[], list[dict[str, Any]]],
    hydrated: Sequence[str] = (),
) -> list[dict[str, Any]]:
    """Run only the declared commands without a reusable passing row (NF-2026-01043).

    Without ``inputs`` nothing is read from or written to the store.
    """

    del authority  # every authority input is already folded into ``inputs``
    if inputs is None:
        return run_declared()
    digests = [_accept_row_digest(command, inputs) for command in commands]
    location = _accept_reuse_location(workspace, route_metadata)
    stored = _load_accept_reuse_rows(location)
    reused: dict[int, dict[str, Any]] = {}
    for index, (command, digest) in enumerate(zip(commands, digests, strict=True)):
        row = stored.get(digest)
        if row is not None and row.get("command", command) == command:
            reused[index] = {**row, "reused": True, "reused_from_digest": digest}
    if 0 < len(reused) < len(commands) and validation_list_is_stateful(commands):
        # NF-2026-03383: partial reuse would run the rest in a new, never
        # configured tree; run the whole list in one and overwrite the store.
        reused = {}
    pending = [index for index in range(len(commands)) if index not in reused]
    if not pending:
        return [reused[index] for index in range(len(commands))]
    token = (
        _DECLARED_COMMAND_SUBSET.set(tuple((index, commands[index]) for index in pending))
        if reused
        else None
    )
    # NF-2026-03187: each green row is stored the moment it finishes, so a
    # finalizer that dies mid-run leaves the rows that already passed.
    finished = dict(reused)

    def store_row(position: int, row: Mapping[str, Any]) -> None:
        try:
            index = pending[position]
            # A narrowing that did not line up maps to no command: store nothing.
            if not _accept_row_passed(row) or row.get("command") != commands[index]:
                return
            finished[index] = dict(row)
            order = sorted(finished)
            _store_accept_reuse_rows(
                location, [digests[i] for i in order], [finished[i] for i in order]
            )
        except Exception:  # noqa: BLE001 -- a failed store never fails the validation
            return

    sink_token = _DECLARED_ROW_SINK.set(store_row)
    narrowed_failure_unaligned = False
    try:
        executed = run_declared()
    except ValidationRunError as exc:
        merged = _merge_accept_rows(
            commands, pending, reused, getattr(exc, "results", None) or []
        )
        if merged is not None:
            exc.results = merged
            if not isinstance(exc, ValidationEnvironmentBlocked) and not hydrated:
                _store_accept_reuse_rows(location, digests, merged)
            raise
        if not reused:
            raise
        # Unaligned rows from a narrowed failing run prove nothing: run whole.
        narrowed_failure_unaligned = True
    finally:
        _DECLARED_ROW_SINK.reset(sink_token)
        if token is not None:
            _DECLARED_COMMAND_SUBSET.reset(token)
    if narrowed_failure_unaligned:
        return run_declared()
    merged = _merge_accept_rows(commands, pending, reused, executed)
    if merged is None:
        # Rows that do not line up with the narrowing prove nothing: run whole.
        executed = run_declared()
        merged = _merge_accept_rows(commands, list(range(len(commands))), {}, executed)
        if merged is None:
            return [dict(row) for row in executed]
    if not hydrated:  # NF-2026-03289: the tree identity lacked the hydrated file
        _store_accept_reuse_rows(location, digests, merged)
    return merged


def run_union_validations_once(
    workspace: WorkerWorkspace,
    authority: Mapping[str, Any],
    route_metadata: Mapping[str, Any],
    candidate_changed_paths: Iterable[str],
    *,
    combined_tree: Mapping[str, Any],
    snapshot_base_oid: str,
    run_declared: Callable[[], list[dict[str, Any]]],
    route_resolver: RouteResolver,
    reuse: Mapping[str, Any] | None = None,
) -> tuple[list[dict[str, Any]], dict[str, Any] | None]:
    """Declared validations for a union the caller already built (NF-2026-01317).

    Returns ``(rows, record)``.  ``record`` is a ``reuse`` mapping the later
    full-snapshot run accepts, so the same combined tree is never validated
    twice in one accept; ``None`` when the identity could not be derived, so
    the later run always falls toward running.  A matching finalizer record
    runs nothing; any other case runs ``run_declared`` exactly once.
    """

    candidate = sorted({str(value) for value in candidate_changed_paths})
    commands = declared_validation_commands(authority)
    if not commands or not candidate:
        return run_declared(), None
    identity = combined_tree_identity(
        workspace, authority, route_metadata, candidate, route_resolver=route_resolver
    )
    reused = _reusable_finalizer_rows(
        reuse, identity=identity, workspace=workspace, command_count=len(commands)
    )
    if reused is not None:
        # The receipt rides beside the snapshot, which stays byte-identical to the
        # finalizer's so accept_neighbour_tests can still compare the two.
        return reused[0], {
            **dict(reuse or {}),
            "tree_identity_receipt": _identity_receipt(reused[1]),
        }
    # NF-2026-01043: incremental by default -- a retried accept re-executes only
    # the rows whose recorded digest is unknown, changed, or failed.
    rows = _run_declared_incrementally(
        workspace,
        authority,
        route_metadata,
        commands,
        _accept_reuse_inputs(
            workspace,
            authority,
            route_metadata,
            candidate,
            identity=identity,
            snapshot_base_oid=snapshot_base_oid,
            route_resolver=route_resolver,
        ),
        run_declared,
    )
    if identity is None:
        return rows, None
    snapshot = {
        "schema_id": "aiworkhub.full_validation_snapshot.v1",
        "request_id": workspace.request_id,
        "repo": str(workspace.repo),
        "source_base_oid": workspace.base_oid,
        "snapshot_base_oid": snapshot_base_oid,
        "combined_tree": dict(combined_tree),
        "tree_identity_sha256": str(identity),
        **_identity_record_fields(identity),
        "validations_all_passed": not any(
            validation_runner._is_failing_row(row) for row in rows
        ),
    }
    return rows, {
        "full_validation_snapshot": snapshot,
        "validations": rows,
        "reused_from": ACCEPT_UNION_REUSE_SOURCE,
    }


_PYTHON_LAUNCHER = re.compile(r"python(?:3(?:\.\d+)?)?(?:\.exe)?", re.IGNORECASE)


def semantic_row_targets(command: Any) -> tuple[str, ...] | None:
    """The test paths a plain ``[python -m] pytest`` row collects whole, else ``None``.

    A named subset of ``accept_neighbour_tests._pytest_whole_files``: the command
    must also start with the runner itself and name only paths under ``tests/``,
    so an option value, ``--pyargs`` or a wrapper script never passes for a test.
    """
    from . import accept_neighbour_tests
    from . import test_impact_select as _impact
    from .task_templates import split_command_argv

    if not isinstance(command, str):
        return None
    try:
        tokens = [token.strip("\"'") for token in split_command_argv(command)]
    except (TypeError, ValueError):
        return None
    launcher = tokens[0].replace("\\", "/").rsplit("/", 1)[-1] if tokens else ""
    if launcher != "pytest" and not (
        _PYTHON_LAUNCHER.fullmatch(launcher) and tokens[1:3] == ["-m", "pytest"]
    ):
        return None
    targets = tuple(accept_neighbour_tests._pytest_whole_files([command]))
    if not targets:
        return None
    for target in targets:
        directory = target == "tests" or (
            target.startswith("tests/") and not target.endswith(".py")
        )
        if not (directory or _impact.is_test_module(target)):
            return None
    return targets


# NF-2026-03383: the one family of declared commands that are self-contained --
# each reads the candidate tree and writes nothing a later row needs -- so a row
# of one may come from the store while its neighbours run in a new tree.
_SELF_CONTAINED_MODULES = frozenset({"ruff", "mypy", "py_compile", "compileall"})
_SELF_CONTAINED_PROGRAMS = frozenset({"ruff", "mypy"})
_SELF_CONTAINED_NODE_FLAGS = frozenset({"--test", "--check"})


def validation_row_is_self_contained(command: Any) -> bool:
    """Whether *command* (a string or an argv) is a pytest/ruff/mypy/compile/node-check row.

    Fail closed: anything unparsed, chained, empty or unknown is ``False``.
    """
    from .task_templates import split_command_argv
    from .validation_row_env import strip_leading_assignments

    try:
        if isinstance(command, str):
            if len(validation_runner._command_segments(command)) != 1:
                return False
            tokens = [token.strip("\"'") for token in split_command_argv(command)]
        elif isinstance(command, (list, tuple)) and all(isinstance(t, str) for t in command):
            tokens = list(command)
        else:
            return False
        tokens = strip_leading_assignments(tokens)
    except (TypeError, ValueError):
        return False
    if not tokens:
        return False
    if _worker_workspace._is_pytest_validation_command(tokens):
        return True
    program = validation_runner._program_basename(tokens[0]).lower()
    if program.endswith(".exe"):
        program = program[: -len(".exe")]
    if program in _SELF_CONTAINED_PROGRAMS:
        return True
    if program == "node":
        return len(tokens) > 1 and tokens[1] in _SELF_CONTAINED_NODE_FLAGS
    module, _rest = validation_runner._python_module_selection(tokens)
    return module is not None and validation_runner._module_basename(module) in _SELF_CONTAINED_MODULES


def validation_list_is_stateful(commands: Iterable[Any]) -> bool:
    """A list is stateful unless EVERY command is self-contained (unknown means stateful).

    A stateful list runs whole in one tree: a build folder written by row 0 is
    read by row 1, so no row may come from the store while another one runs.
    """
    return not all(validation_row_is_self_contained(command) for command in commands)


def enforce_behavioral_gate(
    authority: Mapping[str, Any],
    validations: Iterable[Mapping[str, Any]],
    quality_gate: dict[str, Any],
) -> dict[str, Any]:
    gate = quality_evidence.evaluate_behavioral_gate(authority, validations)
    quality_gate["behavioral_gate"] = gate
    # NF-2026-02620: roles waiting only for the host stage's measurement are
    # recorded (still not passed); the accept-time host fold decides them.
    if (
        gate.get("applicable")
        and not gate.get("passed")
        and not quality_evidence.behavioral_gate_awaits_host(gate)
    ):
        raise WorkspaceError(
            "behavioral_gate_failed:" + str(gate.get("reason") or "unknown")[:300]
        )
    return gate


def is_operational_validation_failure(terminal_state: str, error: str) -> bool:
    return terminal_state == "validation_failed" and (
        error.startswith("validation_exec_scratch_unavailable:")
        or error.startswith("validation_failed:validation_exec_scratch_unavailable:")
    )


VALIDATION_ENVIRONMENT_RESTRICTION_PREFIXES = (
    "validation_executable_unavailable:",
    "validation_pytest_runtime_unavailable:",
    "validation_pytest_runtime_missing_pytest:",
    "validation_exec_scratch_unavailable:",
    "unsupported_sandbox_backend:",
    "validation_unsupported_in_sandbox:",
)


def terminal_state_for_workspace_error(exc: WorkspaceError) -> str:
    if isinstance(exc, ValidationEnvironmentBlocked):
        return "finalize_failed"
    if isinstance(exc, ValidationRunError):
        return "validation_failed"
    error = str(exc)
    if error.startswith("scope_violation") or error.startswith("symlink_output"):
        return "scope_rejected"
    validation_failures = (
        "required_output",
        "quality_gate",
        "behavioral_gate",
        "residual_contract",
        "research_result",
    )
    if error.startswith(validation_failures):
        return "validation_failed"
    # promotion_merge_* errors (conflict / changed since validation / parent changed) are promotion conflicts (NF-2026-01381).
    # The full text, with its NF-2026-01960 sha256 tail, stays on the error; only the prefix is typed here.
    if error.startswith(PROMOTION_CONFLICT_PREFIXES):
        return "promotion_conflict"
    if error.startswith(VALIDATION_ENVIRONMENT_RESTRICTION_PREFIXES):
        return "finalize_failed"
    if error.startswith("validation_") or error.startswith(
        "invalid_validation_command"
    ):
        return "validation_failed"
    return "finalize_failed"


def replay_terminal_state(
    terminal_state: str,
    metadata: Mapping[str, Any],
    validations: list[dict[str, Any]],
) -> str:
    """Reclassify an unrun validation-only replay from validation_failed."""
    if terminal_state != "validation_failed":
        return terminal_state
    if metadata.get("execution_mode") != "validation_only_replay":
        return terminal_state
    try:
        declared = declared_validation_commands(metadata)
    except WorkspaceError:
        return terminal_state
    if not declared or list(validations):
        return terminal_state
    return "finalize_failed"


def refusal_attempt_evidence(
    exc: BaseException,
) -> tuple[list[dict[str, Any]], dict[str, Any] | None]:
    """NF-2026-02471: the rows and full neighbour record a refusal carries, uncut.

    A finalization-neighbour refusal attaches ``results`` (declared rows then the
    ``finalization_neighbour`` rows) and ``neighbour_record`` (cause, exit_code,
    full command, output_tail, per-row tails, selected tests). The error text is
    cut by the store, so the finalizer seals these into the attempt artifact.
    Anything that is not a sequence of mappings / a mapping yields nothing.
    """
    raw_rows = getattr(exc, "results", None)
    rows = (
        [dict(row) for row in raw_rows if isinstance(row, Mapping)]
        if isinstance(raw_rows, (list, tuple))
        else []
    )
    record = getattr(exc, "neighbour_record", None)
    return rows, (dict(record) if isinstance(record, Mapping) else None)


def _tag_validated_base(exc: BaseException, snapshot: Any) -> None:
    """NF-2026-03400: name the combined tree's HEAD on the failure that leaves its run.

    The same exception is re-raised by the caller; a snapshot without a string
    ``base_oid`` (a test double) tags nothing and never raises.
    """
    from .validation_base_triage import VALIDATED_OID_FIELD

    oid = getattr(snapshot, "base_oid", None)
    if isinstance(oid, str) and oid.strip():
        setattr(exc, VALIDATED_OID_FIELD, oid.strip())


def validated_base_evidence(exc: BaseException) -> dict[str, str]:
    """NF-2026-03400: the terminal-evidence field a combined-tree failure carries, else ``{}``.

    Only a failure tagged by ``run_full_snapshot_validations`` yields the field, so a
    failure from the worker's own tree keeps the replay on the claim commit.
    """
    from .validation_base_triage import VALIDATED_OID_FIELD

    oid = getattr(exc, VALIDATED_OID_FIELD, None)
    return {VALIDATED_OID_FIELD: oid} if isinstance(oid, str) and oid.strip() else {}


def validation_environment_evidence(
    terminal_state: str,
    metadata: Mapping[str, Any],
    validations: Iterable[Mapping[str, Any]],
    required_output_records: Iterable[Mapping[str, Any]],
) -> dict[str, Any]:
    """NF-2026-01671: the finalizer's two terminal-evidence keys for a
    sandbox-signature ``validation_failed``, or ``{}``.

    Classification only: the recovery plan is a manager's to execute, and
    nothing here launches a provider or runs the candidate. It can never move
    the terminal either -- any exception yields ``{}``, exactly what a
    non-matching failure carries -- so state, routing, error and cleanup stay
    the finalizer's own.
    """
    try:
        disposition = terminal_failure_classification.validation_environment_disposition(
            terminal_state=terminal_state,
            validations=list(validations),
            required_outputs=metadata.get("required_outputs") or [],
            required_output_records=list(required_output_records),
            task_id=str(metadata.get("task_id") or ""),
        )
        if disposition is None:
            return {}
        return {
            "validation_environment_recovery": disposition.pop(
                "validation_environment_recovery"
            ),
            "validation_environment_disposition": disposition,
        }
    except Exception:  # noqa: BLE001 -- evidence must never change a terminal
        return {}
