"""Pure and dependency-injected validation helpers for ``process_launcher``."""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import sys
import subprocess
import tempfile
import time
import uuid
from collections import Counter
from contextvars import ContextVar
from pathlib import Path, PurePosixPath, PureWindowsPath
from threading import Lock
from typing import Any, Callable, Iterable, Mapping

from . import quality_evidence, terminal_failure_classification, validation_runner
from . import finalize_retry_dispatch as _finalize_dispatch
from .promotion_conflict_detail import PROMOTION_CONFLICT_PREFIXES
from . import toolchain_authority as _toolchain_authority
from . import worker_workspace as _worker_workspace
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
            if isinstance(row, Mapping)
            and (row.get("timed_out") or row.get("returncode") not in (0, None))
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
            node_id = line.split(" ", 1)[1].split(" - ", 1)[0].strip()
            if not node_id:
                raise WorkspaceError("baseline_pytest_failures_unparsed")
            parsed.append(node_id)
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
            if len(baseline_rows) != 1:
                raise WorkspaceError("baseline_validation_receipt_count_mismatch")
            baseline_row = dict(baseline_rows[0])
            if baseline_validation_identity(row) != baseline_validation_identity(
                baseline_row
            ):
                raise WorkspaceError("baseline_validation_authority_mismatch")
            if is_pytest:
                _record_pytest_suite_vs_base(row, baseline_row, workspace.base_oid)
                continue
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
                "base_oid": workspace.base_oid,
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
        return candidate
    finally:
        if baseline_workspace is not None:
            cleanup_workspace(
                baseline_workspace.repo,
                baseline_workspace.path,
                baseline_workspace.home,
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
    parts = PureWindowsPath(recorded).parts
    for index in range(len(parts) - 1):
        if (
            parts[index].lower().startswith("union2_")
            and parts[index + 1].lower() == "worktree"
        ):
            rest = parts[index + 2 :]
            if not rest or any(
                part == ".." or PureWindowsPath(part).drive or PureWindowsPath(part).root
                for part in rest
            ):
                return False
            candidate = root.joinpath(*rest)
            try:
                candidate.relative_to(root)
            except ValueError:
                return False
            return candidate.exists()
    return False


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
    # NF-2026-02797: a narrowed native row runs its plan's commands in its place;
    # folded back before roles are stamped, so it keeps its declared name and role.
    native_rows = _NATIVE_ROW_SELECTIONS.get()
    if native_rows is not None:
        _NATIVE_ROW_SELECTIONS.set(None)
        if any(command in native_rows for command in commands):
            run_validations = _native_selection_runner(
                run_validations, list(commands), native_rows
            )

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
    try:
        results = run_validations(workspace, commands, **route)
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
    # NF-2026-02826: the digest of what canonical drift cannot move (candidate,
    # commands, toolchain, route, interpreter), and of canonical itself (HEAD plus
    # its uncommitted delta outside the candidate).
    run_inputs: str | None = None
    canonical: str | None = None

    def __new__(
        cls,
        digest: str,
        *,
        key: str,
        head_oid: str | None,
        closure: Iterable[str] = (),
        stable: str | None = None,
        run_inputs: str | None = None,
        canonical: str | None = None,
    ) -> "TreeIdentity":
        self = super().__new__(cls, digest)
        self.key = key
        self.head_oid = head_oid
        self.closure = frozenset(closure)
        self.stable = stable
        self.run_inputs = run_inputs
        self.canonical = canonical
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
    run_inputs = getattr(identity, "run_inputs", None)
    return {
        "tree_identity_key": getattr(identity, "key", EXACT_HEAD_KEY),
        "tree_identity_head_oid": getattr(identity, "head_oid", None),
        "moved_paths_outside_closure": 0,
        # NF-2026-02517: only a snapshot carrying this may be reused by decision.
        **({"tree_identity_stable_sha256": stable} if isinstance(stable, str) else {}),
        # NF-2026-02826: only a snapshot carrying this may lend rows across drift
        # plus a correction.
        **(
            {"tree_identity_run_inputs_sha256": run_inputs}
            if isinstance(run_inputs, str)
            else {}
        ),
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
            run_inputs=_semantic_digest({
                name: value
                for name, value in payload.items()
                if name not in {"identity_key", "canonical_delta", *anchor}
            }),
            canonical=_semantic_digest(
                {"head_oid": head_oid, "canonical_delta": canonical_delta}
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
    # NF-2026-02586: the rows a selector proof carried over are not executed.
    proven, semantic_evidence = _semantic_proven_rows(reuse, commands, identity)
    snapshot, combined_tree = create_snapshot(workspace, authority, candidate)
    materialize_ms = int((time.monotonic() - materialize_started) * 1000)
    try:
        _finalize_dispatch.note_validating(len(commands))
        commands_started = time.monotonic()

        # NF-2026-02952: a sparse combined tree whose run misses a tracked input is
        # expanded to full once and the same run repeats; the note joins the record.
        tree_notes: dict[str, Any] = {}

        def run_all() -> list[dict[str, Any]]:
            from . import worker_materialize, worker_workspace as _ww

            snapshot_path = getattr(snapshot, "path", None)
            rows: list[dict[str, Any]] = worker_materialize.rerun_full_on_missing_input(
                Path(snapshot_path) if snapshot_path is not None else None,
                workspace.repo,
                lambda: run_declared_validations(
                    snapshot,
                    authority,
                    route_metadata,
                    run_validations=run_validations,
                    route_resolver=route_resolver,
                    baseline_comparer=baseline_comparer,
                ),
                run=_ww._run,
                timeout=_ww.WORKTREE_CREATE_TIMEOUT_SECONDS,
                failure=lambda detail: WorkspaceError(
                    "full_snapshot_tree_full_expansion_failed:" + detail[-300:]
                ),
                record=tree_notes,
            )
            return rows

        # No store inputs here: only the proven rows narrow this run.
        validations = _run_declared_incrementally(
            workspace, authority, route_metadata, commands, None, run_all, proven,
            _native_row_selections(semantic_evidence),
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
            **({SEMANTIC_EVIDENCE_KEY: semantic_evidence} if semantic_evidence else {}),
            **tree_notes,  # NF-2026-02952: validation_tree_expanded_full, when it happened
        }
        if all_passed:  # NF-2026-02069: neighbours on this sealed tree
            from . import accept_neighbour_tests

            # NF-2026-02607: a replay of this candidate resumes the neighbour stage from
            # its prior red record, found in ``reuse`` as the proven rows above are;
            # passed only when there is one, so a stand-in runner keeps its signature.
            prior = accept_neighbour_tests.prior_neighbour_reuse(reuse)
            resume = (
                {"prior": prior, "combined_tree": combined_tree} if prior is not None else {}
            )
            neighbours = accept_neighbour_tests.run_finalization_neighbours(
                workspace.repo, candidate, authority, commands, workspace=snapshot,
                candidate_root=snapshot.path,
                request_id=workspace.request_id,  # NF-2026-02560: record its impact shard
                route_metadata=route_metadata, run=lambda ws, auth, meta: (
                    run_declared_validations(
                        ws, auth, meta, run_validations=run_validations,
                        route_resolver=route_resolver, baseline_comparer=baseline_comparer,
                    )
                ),
                **resume,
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
    finally:
        cleanup_workspace(snapshot.repo, snapshot.path, snapshot.home)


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
    # NF-2026-02586: a row a selector proof carried over is stored as a plain row.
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
# NF-2026-02797: set beside the subset and consumed at the same point; declared
# command -> the native plan's commands that run in its place, with their evidence.
_NATIVE_ROW_SELECTIONS: ContextVar[Mapping[str, Mapping[str, Any]] | None] = ContextVar(
    "aiworkhub_native_row_selections", default=None
)


def _native_selection_runner(
    inner: ValidationRunner, commands: list[str], selections: Mapping[str, Mapping[str, Any]]
) -> ValidationRunner:
    """``inner`` running each selected row's plan commands in its place, folded back.

    Only a call for exactly ``commands`` is expanded; any other call (a replay of a
    rewritten command) passes through unchanged.
    """
    groups = [
        tuple(selections[command][NATIVE_EXECUTED_COMMANDS_KEY])
        if command in selections
        else (command,)
        for command in commands
    ]
    expanded = [command for group in groups for command in group]

    def run(workspace: Any, run_commands: Iterable[str], **route: Any) -> list[dict[str, Any]]:
        requested = list(run_commands)
        if requested != commands:
            return inner(workspace, requested, **route)
        try:
            rows = [dict(row) for row in inner(workspace, expanded, **route)]
        except ValidationRunError as exc:
            exc.results = _fold_native_rows(commands, groups, selections, exc.results or [])
            raise
        if len(rows) != len(expanded):
            raise WorkspaceError("validation_receipt_count_mismatch")
        return _fold_native_rows(commands, groups, selections, rows)

    return run


def _fold_native_rows(
    commands: list[str],
    groups: list[tuple[str, ...]],
    selections: Mapping[str, Mapping[str, Any]],
    rows: Iterable[Mapping[str, Any]],
) -> list[dict[str, Any]]:
    """One row per declared command; a run cut short yields only the rows it reached."""
    executed = [dict(row) for row in rows]
    folded: list[dict[str, Any]] = []
    cursor = 0
    for command, group in zip(commands, groups, strict=True):
        chunk = executed[cursor : cursor + len(group)]
        cursor += len(group)
        if not chunk:
            break
        if command not in selections:
            folded.append(chunk[0])
            continue
        failing = next(
            (row for row in chunk if validation_runner._is_failing_row(row)), None
        )
        row = dict(failing if failing is not None else chunk[-1])
        complete = len(chunk) == len(group)
        if failing is None and not complete:
            row["returncode"] = 1  # a selection cut short never passes
        row["command"] = command
        row["timed_out"] = any(bool(item.get("timed_out")) for item in chunk)
        row[NATIVE_ROW_SELECTION_KEY] = {
            **dict(selections[command]),
            "complete": complete,
            "executed": [
                {
                    "command": item.get("command"),
                    "returncode": item.get("returncode"),
                    "timed_out": bool(item.get("timed_out")),
                }
                for item in chunk
            ],
        }
        folded.append(row)
    return folded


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
            os.replace(temporary, path)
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
    proven: Mapping[int, dict[str, Any]] | None = None,
    native: Mapping[int, Mapping[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """Run only the declared commands without a reusable passing row (NF-2026-01043).

    ``proven`` (NF-2026-02586) adds the rows a selector proof carried over, through
    the same narrowing; a row whose exact digest is recorded passing keeps that
    record first.  ``native`` (NF-2026-02797) runs a pending row's plan commands in
    its place, under its declared name.  Without ``inputs`` nothing is read from or
    written to the store.
    """

    del authority  # every authority input is already folded into ``inputs``
    if inputs is None and not proven and not native:
        return run_declared()
    digests = [_accept_row_digest(command, inputs or {}) for command in commands]
    location = (
        _accept_reuse_location(workspace, route_metadata) if inputs is not None else None
    )
    stored = _load_accept_reuse_rows(location)
    reused: dict[int, dict[str, Any]] = {}
    for index, (command, digest) in enumerate(zip(commands, digests, strict=True)):
        row = stored.get(digest)
        if row is not None and row.get("command", command) == command:
            reused[index] = {**row, "reused": True, "reused_from_digest": digest}
    for index, row in (proven or {}).items():
        reused.setdefault(index, dict(row))
    selections = {
        commands[index]: dict(selection)
        for index, selection in (native or {}).items()
        if 0 <= index < len(commands)
        and index not in reused
        and selection.get("declared_command") == commands[index]
    }
    pending = [index for index in range(len(commands)) if index not in reused]
    if not pending:
        return [reused[index] for index in range(len(commands))]
    token = (
        _DECLARED_COMMAND_SUBSET.set(tuple((index, commands[index]) for index in pending))
        if reused or selections
        else None
    )
    native_token = _NATIVE_ROW_SELECTIONS.set(selections) if selections else None
    narrowed_failure_unaligned = False
    try:
        executed = run_declared()
    except ValidationRunError as exc:
        merged = _merge_accept_rows(
            commands, pending, reused, getattr(exc, "results", None) or []
        )
        if merged is not None:
            exc.results = merged
            if not isinstance(exc, ValidationEnvironmentBlocked):
                _store_accept_reuse_rows(location, digests, merged)
            raise
        if not reused:
            raise
        # Unaligned rows from a narrowed failing run prove nothing: run whole.
        narrowed_failure_unaligned = True
    finally:
        if token is not None:
            _DECLARED_COMMAND_SUBSET.reset(token)
        if native_token is not None:
            _NATIVE_ROW_SELECTIONS.reset(native_token)
    if narrowed_failure_unaligned:
        return run_declared()
    merged = _merge_accept_rows(commands, pending, reused, executed)
    if merged is None:
        # Rows that do not line up with the narrowing prove nothing: run whole.
        executed = run_declared()
        merged = _merge_accept_rows(commands, list(range(len(commands))), {}, executed)
        if merged is None:
            return [dict(row) for row in executed]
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
    # NF-2026-02586: and none whose earlier pass a selector proof carried over.
    proven, semantic_evidence = _semantic_proven_rows(reuse, commands, identity)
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
        proven,
        _native_row_selections(semantic_evidence),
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
        **({SEMANTIC_EVIDENCE_KEY: semantic_evidence} if semantic_evidence else {}),
    }
    return rows, {
        "full_validation_snapshot": snapshot,
        "validations": rows,
        "reused_from": ACCEPT_UNION_REUSE_SOURCE,
    }


# --- NF-2026-02586: function-level accept re-validation ----------------------
#
# A canonical HEAD that moved during accept, or a manager correction, used to
# re-run every declared row.  Each row that is a plain pytest run is now judged
# by ``test_impact_select.select_tests`` over exactly the changed lines: a row
# none of whose test files the selector picks keeps its earlier passing result,
# every other row runs again.  Whatever the selector cannot prove -- a
# full-suite answer, a missing map, an unmapped or non-Python path, a row that
# is no plain pytest run, any exception -- runs the row exactly as before.
SEMANTIC_ROW_REUSE_KEY = "semantic_row_reuse"
SEMANTIC_EVIDENCE_KEY = "semantic_revalidation"
SEMANTIC_REVALIDATION_SCHEMA_ID = "aiworkhub.accept_semantic_revalidation.v1"
SEMANTIC_DECISION_REUSED = "reused"
SEMANTIC_DECISION_RERUN = "rerun"
SEMANTIC_TRIGGER_HEAD_MOVE = "head_move"
SEMANTIC_TRIGGER_MANAGER_CORRECTION = "manager_correction"
SEMANTIC_TRIGGER_DRIFT_PLUS_CORRECTION = "drift_plus_correction"
# NF-2026-02826: the canonical state (``TreeIdentity.canonical``) a block was proven on.
_SEMANTIC_CANONICAL_PIN_KEY = "canonical_sha256"
# Beyond this many paths the selector is not consulted and every row runs: it
# bounds the selector's argv and the synthetic commits' git calls.
SEMANTIC_PATH_LIMIT = 512
_SEMANTIC_REASON_CHARS = 300
_PYTHON_LAUNCHER = re.compile(r"python(?:3(?:\.\d+)?)?(?:\.exe)?", re.IGNORECASE)
# A fixed identity and date keep the synthetic correction commits reproducible
# and independent of the host's git configuration.
_SEMANTIC_COMMIT_ENV = {
    "GIT_AUTHOR_NAME": "aiworkhub",
    "GIT_AUTHOR_EMAIL": "aiworkhub@localhost",
    "GIT_AUTHOR_DATE": "1700000000 +0000",
    "GIT_COMMITTER_NAME": "aiworkhub",
    "GIT_COMMITTER_EMAIL": "aiworkhub@localhost",
    "GIT_COMMITTER_DATE": "1700000000 +0000",
}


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


def _semantic_digest(subject: Mapping[str, Any]) -> str:
    blob = json.dumps(subject, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def _unproven(subject: Mapping[str, Any], reason: str) -> dict[str, Any]:
    reason = reason[:_SEMANTIC_REASON_CHARS]
    return {
        "ok": False,
        "reason": reason,
        "selected": [],
        "changed_paths": [],
        "selector_digest": _semantic_digest({**subject, "refused": reason}),
    }


def semantic_selection_proof(
    root: Path,
    base: str,
    *,
    head: str | None = None,
    paths: Iterable[str] = (),
    map_path: Path | None = None,
) -> dict[str, Any]:
    """One ``select_tests`` answer for ``base..head`` over ``paths``, or why it proves nothing.

    ``ok`` only when the recorded map is readable, every requested path is a
    Python file the diff shows, and every changed path is mapped (a new test
    module excepted: the selector picks it whole).
    """
    from . import test_impact_select as _impact

    requested = sorted({str(path).replace("\\", "/") for path in paths})
    subject: dict[str, Any] = {"base": str(base or ""), "head": head, "paths": requested}
    try:
        if not base:
            return _unproven(subject, "selector_base_unknown")
        if not requested:
            return _unproven(subject, "no_changed_paths")
        if len(requested) > SEMANTIC_PATH_LIMIT:
            return _unproven(subject, f"changed_paths_over_limit:{len(requested)}")
        for path in requested:
            if not path.endswith(".py"):
                return _unproven(subject, f"non_python_changed_path:{path}")
        map_file = (
            Path(map_path)
            if map_path is not None
            else _impact.map_directory(Path(root)) / _impact.MAP_FILE_NAME
        )
        payload, problem = _impact.load_map(map_file)
        digests = payload.get("digests") if payload is not None else None
        tests = payload.get("tests") if payload is not None else None
        if (
            problem is not None
            or not isinstance(digests, Mapping)
            or not isinstance(tests, Mapping)
        ):
            return _unproven(
                subject, f"recorder_map_unavailable:{problem or 'map_schema_mismatch'}"
            )
        recorded_tests = sorted(
            {
                str(
                    row.get("file")
                    if isinstance(row, Mapping) and row.get("file")
                    else str(nodeid).split("::", 1)[0]
                ).replace("\\", "/")
                for nodeid, row in tests.items()
            }
        )
        subject["map_sha256"] = hashlib.sha256(map_file.read_bytes()).hexdigest()
        result = _impact.select_tests(
            Path(root), str(base), head=head, paths=requested, map_path=map_file
        )
        subject["selection"] = result.to_json()
        if result.full_suite_required:
            return _unproven(
                subject, "full_suite_required:" + ";".join(result.full_suite_reasons)
            )
        changed = sorted(str(path) for path in result.changed_paths)
        for path in changed:
            if not path.endswith(".py"):
                return _unproven(subject, f"non_python_changed_path:{path}")
            if path not in digests and not _impact.is_test_module(path):
                return _unproven(subject, f"unmapped_changed_path:{path}")
        unseen = [path for path in requested if path not in changed]
        if unseen:
            # A path the validated tree held differently, which the diff no longer
            # shows (reverted, ignored by the selector): nothing is proven about it.
            return _unproven(subject, f"changed_path_not_in_diff:{unseen[0]}")
        return {
            "ok": True,
            "reason": "selector_proved",
            "selected": sorted(str(test) for test in result.selected),
            "changed_paths": changed,
            # Test files the map holds recordings for: a row naming any other one
            # is unproven, since the selector can never pick what it never saw.
            "recorded_tests": recorded_tests,
            "selector_digest": _semantic_digest(subject),
        }
    except Exception as exc:  # noqa: BLE001 -- any doubt runs every row
        return _unproven(subject, f"selector_error:{type(exc).__name__}")


def _semantic_prior_passed(row: Any, command: str) -> bool:
    return (
        isinstance(row, Mapping)
        and row.get("command", command) == command
        and not isinstance(row.get("returncode"), bool)
        and _accept_row_passed(row)
    )


# --- NF-2026-02797: the declared full native row, narrowed by the native plan ----------
#
# ``native_test_impact.native_row_proof`` names the declared rows that ARE the project's
# declared full test command, and plans the changed paths.  A proven plan runs only its
# affected commands under the declared row's name, the receipt recording which and why;
# a plan proving no affected test carries the earlier row over; anything else -- and a
# canonical that moved after the proof -- runs the full row exactly as before.
NATIVE_EXECUTED_COMMANDS_KEY = "executed_commands"
NATIVE_ROW_SELECTION_KEY = "native_row_selection"
_NATIVE_PIN_HEAD_KEY = "native_canonical_head"
_NATIVE_PIN_CANONICAL_KEY = "native_canonical_sha256"
_NATIVE_EVIDENCE_FIELDS = ("selection_method", "native_test_impact")


def _native_proof_rows(native: Any) -> frozenset[str]:
    """The declared commands a native proof decides; empty without one.

    A plain pytest row stays its own selector proof's, even when the project
    declares it as its full test command: pytest reuse behaves exactly as before.
    """
    rows = native.get("commands") if isinstance(native, Mapping) else None
    if not isinstance(rows, (list, tuple)):
        return frozenset()
    return frozenset(str(row) for row in rows if semantic_row_targets(str(row)) is None)


def _native_commands_valid(value: Any) -> bool:
    return (
        isinstance(value, list)
        and bool(value)
        and all(isinstance(command, str) and command.strip() for command in value)
    )


def _native_row_decision(
    index: int, command: str, rows: list[Any] | None, count: int, native: Mapping[str, Any]
) -> dict[str, Any]:
    """``rerun`` narrowed to the plan's commands, ``reused``, or the full ``rerun`` and why."""
    entry: dict[str, Any] = {
        "index": index,
        "command": command,
        "decision": SEMANTIC_DECISION_RERUN,
        "reason": "",
        "selector_digest": str(native.get("digest") or ""),
    }
    executed = native.get(NATIVE_EXECUTED_COMMANDS_KEY)
    head = native.get(_NATIVE_PIN_HEAD_KEY)
    if native.get("ok") is not True:
        reason = f"native_selection_refused:{native.get('reason') or 'unproven'}"
    elif rows is None or len(rows) != count:
        reason = "prior_rows_misaligned"
    elif not _semantic_prior_passed(rows[index], command):
        reason = "no_passing_prior_row"
    elif not isinstance(head, str) or not head:
        reason = "native_selection_refused:canonical_head_unknown"
    elif executed != [] and not _native_commands_valid(executed):
        reason = "native_selection_refused:executed_commands_invalid"
    else:
        entry.update({key: native[key] for key in _NATIVE_EVIDENCE_FIELDS if key in native})
        entry[_NATIVE_PIN_HEAD_KEY] = head
        if isinstance(native.get(_NATIVE_PIN_CANONICAL_KEY), str):
            entry[_NATIVE_PIN_CANONICAL_KEY] = native[_NATIVE_PIN_CANONICAL_KEY]
        if executed == []:
            entry.update(decision=SEMANTIC_DECISION_REUSED, reason="native_no_affected_test")
        else:
            entry["reason"] = f"native_selection:{native.get('selection_method') or ''}"
            entry[NATIVE_EXECUTED_COMMANDS_KEY] = list(executed)
        return entry
    entry["reason"] = reason[:_SEMANTIC_REASON_CHARS]
    return entry


def _native_pin_moved(item: Mapping[str, Any], identity: Any) -> bool:
    """True unless ``identity`` (the tree about to run) sits on the proven canonical."""
    head = item.get(_NATIVE_PIN_HEAD_KEY)
    if not isinstance(head, str) or not head or head != getattr(identity, "head_oid", None):
        return True
    pinned = item.get(_NATIVE_PIN_CANONICAL_KEY)
    return pinned is not None and pinned != getattr(identity, "canonical", None)


def _native_row_selections(evidence: Any) -> dict[int, dict[str, Any]]:
    """``index -> selection`` for each narrowed row the carried-over evidence still holds."""
    decisions = evidence.get("decisions") if isinstance(evidence, Mapping) else None
    selected: dict[int, dict[str, Any]] = {}
    for item in decisions if isinstance(decisions, list) else ():
        if (
            isinstance(item, Mapping)
            and item.get("decision") == SEMANTIC_DECISION_RERUN
            and isinstance(item.get("index"), int)
            and not isinstance(item.get("index"), bool)
            and _native_commands_valid(item.get(NATIVE_EXECUTED_COMMANDS_KEY))
        ):
            selected[item["index"]] = {
                "schema_id": SEMANTIC_REVALIDATION_SCHEMA_ID,
                "declared_command": str(item.get("command") or ""),
                NATIVE_EXECUTED_COMMANDS_KEY: list(item[NATIVE_EXECUTED_COMMANDS_KEY]),
                "selector_digest": str(item.get("selector_digest") or ""),
                **{key: item[key] for key in _NATIVE_EVIDENCE_FIELDS if key in item},
            }
    return selected


def _semantic_native_proof(
    repo: Path,
    commands: Iterable[str],
    paths: Iterable[str],
    *,
    worktree: Any,
    worktree_paths: Iterable[str],
    identity: Any = None,
) -> dict[str, Any]:
    """The native proof over ``paths``, pinned to the canonical it was measured on.

    A path is deleted when the tree about to run lacks it: ``worktree`` for the
    candidate or corrected ``worktree_paths``, canonical ``repo`` for the rest.
    """
    from . import native_test_impact as _native

    changed = sorted({str(path).replace("\\", "/") for path in paths})
    local = {str(path).replace("\\", "/") for path in worktree_paths}
    deleted: list[str] = []
    refusal = ""
    try:
        for path in changed:
            base = Path(worktree) if path in local and worktree is not None else Path(repo)
            target = _confined_candidate_path(base, path)
            if target is None:
                refusal = f"changed_path_unconfined:{path[:200]}"
                break
            if not os.path.lexists(target):
                deleted.append(path)
    except Exception as exc:  # noqa: BLE001 -- an unknown deletion proves nothing
        refusal = f"deleted_paths_unknown:{type(exc).__name__}"
    proof = _native.native_row_proof(
        Path(repo), [str(command) for command in commands], changed, deleted,
        path_limit=SEMANTIC_PATH_LIMIT, refusal=refusal,
    )
    if proof.get("ok") is not True:
        return proof
    try:
        head = _worker_workspace._run(
            ["git", "rev-parse", "--verify", "HEAD^{commit}"], cwd=Path(repo)
        )
        oid = head.stdout.strip() if head.returncode == 0 else ""
    except Exception:  # noqa: BLE001 -- no pin, no narrowing
        oid = ""
    if not oid:
        return {**proof, "ok": False, "reason": "canonical_head_unknown"}
    proof[_NATIVE_PIN_HEAD_KEY] = oid
    canonical = getattr(identity, "canonical", None)
    if isinstance(canonical, str):
        proof[_NATIVE_PIN_CANONICAL_KEY] = canonical
    return proof


def semantic_row_decisions(
    commands: Iterable[str],
    prior_rows: Any,
    proof: Mapping[str, Any],
    *,
    native: Mapping[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """``reused`` or ``rerun`` with its reason and the selector digest, per declared row.

    A row is reused only when the proof holds, its earlier row passed for the
    same command, it is a plain pytest run, no changed path is one of its test
    paths, no selected test sits in its test paths, and the recorder map holds
    a recording for every test path it names.
    """
    from . import card_contract_advice as _advice

    command_list = [str(command) for command in commands]
    proved = isinstance(proof, Mapping) and proof.get("ok") is True
    digest = str(proof.get("selector_digest") or "") if isinstance(proof, Mapping) else ""
    refusal = (
        str(proof.get("reason") or "") if isinstance(proof, Mapping) else ""
    ) or "selector_unproven"

    def entry(index: int, verdict: str, reason: str) -> dict[str, Any]:
        return {
            "index": index,
            "command": command_list[index],
            "decision": verdict,
            "reason": reason[:_SEMANTIC_REASON_CHARS],
            "selector_digest": digest,
        }

    try:
        rows = list(prior_rows) if isinstance(prior_rows, (list, tuple)) else None
        recorded_raw = proof.get("recorded_tests") if isinstance(proof, Mapping) else None
        recorded = (
            frozenset(str(test) for test in recorded_raw)
            if isinstance(recorded_raw, (list, tuple, set, frozenset))
            else None
        )
        decisions: list[dict[str, Any]] = []
        native_rows = _native_proof_rows(native)
        for index, command in enumerate(command_list):
            if command in native_rows:
                # NF-2026-02797: the declared full native row is the native proof's alone.
                decisions.append(
                    _native_row_decision(index, command, rows, len(command_list), native)
                )
                continue
            if not proved:
                reason = refusal
            elif rows is None or len(rows) != len(command_list):
                reason = "prior_rows_misaligned"
            elif not _semantic_prior_passed(rows[index], command):
                reason = "no_passing_prior_row"
            elif (targets := semantic_row_targets(command)) is None:
                reason = "not_plain_pytest"
            else:
                touched = [
                    path for path in proof["changed_paths"] if _advice._covers(targets, path)
                ]
                hits = [
                    test
                    for test in proof["selected"]
                    if _advice._covers(targets, str(test).split("::", 1)[0])
                ]
                # A test file the map never recorded can never be selected, so an
                # empty selection says nothing about it: such a row runs again.
                # A directory target never counts as recorded: it may also collect
                # a test file the map never recorded, which no selection can name.
                unrecorded = (
                    None
                    if recorded is None
                    else [
                        target
                        for target in targets
                        if not target.endswith(".py")
                        or not any(_advice._covers((target,), test) for test in recorded)
                    ]
                )
                if touched:
                    reason = f"row_test_path_changed:{touched[0]}"
                elif hits:
                    reason = f"selected_tests_in_row:{len(hits)}:{hits[0]}"
                elif unrecorded is None:
                    reason = "recorded_tests_unknown"
                elif unrecorded:
                    reason = f"row_test_unrecorded:{unrecorded[0]}"
                else:
                    decisions.append(
                        entry(index, SEMANTIC_DECISION_REUSED, "no_selected_test_in_row")
                    )
                    continue
            decisions.append(entry(index, SEMANTIC_DECISION_RERUN, reason))
        return decisions
    except Exception as exc:  # noqa: BLE001 -- any doubt runs every row
        return [
            entry(index, SEMANTIC_DECISION_RERUN, f"decision_error:{type(exc).__name__}")
            for index in range(len(command_list))
        ]


def semantic_row_reuse(
    commands: Iterable[str],
    prior_rows: Any,
    proof: Mapping[str, Any],
    *,
    trigger: str,
    native: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """The ``reuse`` mapping that carries per-row decisions into the next run.

    It holds no ``full_validation_snapshot``, so neither the finalizer reuse nor
    the neighbour-test reuse can mistake it for a whole-tree record.
    """
    command_list = [str(command) for command in commands]
    decisions = semantic_row_decisions(command_list, prior_rows, proof, native=native)
    rows = [
        dict(prior_rows[item["index"]])
        if item["decision"] == SEMANTIC_DECISION_REUSED
        else None
        for item in decisions
    ]
    return {
        SEMANTIC_ROW_REUSE_KEY: {
            "schema_id": SEMANTIC_REVALIDATION_SCHEMA_ID,
            "trigger": trigger,
            "decisions": decisions,
            "rows": rows,
        }
    }


def _semantic_proven_rows(
    reuse: Mapping[str, Any] | None, commands: list[str], identity: Any = None
) -> tuple[dict[int, dict[str, Any]], dict[str, Any] | None]:
    """``(index -> carried-over row, evidence)``; ``({}, None)`` without a semantic block.

    A block that names the canonical state it was proven on (NF-2026-02826) carries
    nothing over unless ``identity``, the tree about to run, was measured on it.
    """

    block = reuse.get(SEMANTIC_ROW_REUSE_KEY) if isinstance(reuse, Mapping) else None
    if not isinstance(block, Mapping):
        return {}, None
    evidence: dict[str, Any] = {
        "schema_id": SEMANTIC_REVALIDATION_SCHEMA_ID,
        "trigger": str(block.get("trigger") or ""),
    }
    decisions, rows = block.get("decisions"), block.get("rows")
    refusal = ""
    if not (
        isinstance(decisions, list)
        and isinstance(rows, list)
        and len(decisions) == len(rows) == len(commands)
    ):
        refusal = "semantic_reuse_misaligned"
    elif _SEMANTIC_CANONICAL_PIN_KEY in block:
        pinned = block[_SEMANTIC_CANONICAL_PIN_KEY]
        if not isinstance(pinned, str) or pinned != getattr(identity, "canonical", None):
            refusal = "canonical_moved_since_proof"
    if refusal:
        evidence["decisions"] = [
            {
                "index": index,
                "command": command,
                "decision": SEMANTIC_DECISION_RERUN,
                "reason": refusal,
                "selector_digest": "",
            }
            for index, command in enumerate(commands)
        ]
        return {}, evidence
    proven: dict[int, dict[str, Any]] = {}
    recorded: list[dict[str, Any]] = []
    for index, (item, row) in enumerate(zip(decisions, rows, strict=True)):
        item = dict(item) if isinstance(item, Mapping) else {}
        # NF-2026-02797: a native decision holds only on the canonical it was proven on.
        # One that lost its pin proves nothing, so it counts as moved.
        moved = (
            _NATIVE_PIN_HEAD_KEY in item
            or NATIVE_EXECUTED_COMMANDS_KEY in item
            or item.get("reason") == "native_no_affected_test"
        ) and _native_pin_moved(item, identity)
        refused = "canonical_moved_since_proof" if moved else "semantic_reuse_misaligned"
        if item.get("decision") == SEMANTIC_DECISION_REUSED and (
            moved
            or item.get("command") != commands[index]
            or not _semantic_prior_passed(row, commands[index])
        ):
            item.update(decision=SEMANTIC_DECISION_RERUN, reason=refused)
        if NATIVE_EXECUTED_COMMANDS_KEY in item and (
            moved
            or item.get("command") != commands[index]
            or item.get("decision") != SEMANTIC_DECISION_RERUN
            or not _native_commands_valid(item[NATIVE_EXECUTED_COMMANDS_KEY])
        ):
            item.pop(NATIVE_EXECUTED_COMMANDS_KEY)
            item["reason"] = refused
        if item.get("decision") == SEMANTIC_DECISION_REUSED:
            proven[index] = {
                **dict(row),
                "reused": True,
                "semantic_reuse": True,
                "semantic_selector_digest": str(item.get("selector_digest") or ""),
            }
        else:
            item["decision"] = SEMANTIC_DECISION_RERUN
        recorded.append({**item, "index": index, "command": commands[index]})
    evidence["decisions"] = recorded
    return proven, evidence


def head_move_semantic_reuse(
    repo: Path,
    authority: Mapping[str, Any],
    prior_rows: Any,
    *,
    pinned_head: str | None,
    drift: Iterable[str],
    workspace: WorkerWorkspace,
    changed: Iterable[str],
) -> dict[str, Any]:
    """Per-row decisions after canonical moved from ``pinned_head`` during accept.

    The rows were measured on canonical plus the candidate, so the proof diffs
    ``pinned_head`` against a synthetic commit of the moved canonical checkout
    (held still by the promotion lock, an uncommitted peer promotion counting
    exactly like a commit) with the candidate's ``changed`` bytes laid over it,
    over the drifted and the candidate paths together.  Any failure to build
    that tree leaves the proof unproven, so every row runs again.
    """
    drift, changed = list(drift), list(changed)
    proof = _head_move_proof(
        workspace, Path(repo), str(pinned_head or ""), drift, changed
    )
    commands = declared_validation_commands(authority)
    return semantic_row_reuse(
        commands,
        prior_rows,
        proof,
        trigger=SEMANTIC_TRIGGER_HEAD_MOVE,
        # NF-2026-02797: the declared full native row, narrowed by the native plan.
        native=_semantic_native_proof(
            Path(repo), commands, {*drift, *changed},
            worktree=getattr(workspace, "path", None),
            worktree_paths=changed,
        ),
    )


def _semantic_commit(
    repo: Path, base: str, entries: Mapping[str, bytes | None], scratch: Path
) -> str:
    """A dangling commit of ``base`` with ``entries`` written, or removed for ``None``.

    A private index under ``scratch`` leaves the repository's index and every
    ref alone; only unreachable objects are added, which git's gc collects.
    """
    env = {
        **os.environ,
        **_SEMANTIC_COMMIT_ENV,
        "GIT_INDEX_FILE": str(Path(scratch).resolve() / f"index-{uuid.uuid4().hex}"),
    }

    def git(*args: str, data: bytes | None = None) -> str:
        completed = subprocess.run(
            ["git", "-c", "core.quotePath=false", *args],
            cwd=repo,
            input=data,
            capture_output=True,
            check=False,
            env=env,
        )
        if completed.returncode != 0:
            raise WorkspaceError(f"semantic_commit_failed:{args[0]}:{completed.returncode}")
        return completed.stdout.decode("utf-8", "replace").strip()

    git("read-tree", base)
    blobs: dict[str, str] = {}
    records: list[bytes] = []
    for relative, data in sorted(entries.items()):
        if data is None:
            records.append(b"0 " + b"0" * len(base) + b"\t" + relative.encode("utf-8"))
            continue
        key = hashlib.sha256(data).hexdigest()
        if key not in blobs:
            blobs[key] = git("hash-object", "-w", "--no-filters", "--stdin", data=data)
        records.append(f"100644 {blobs[key]}\t{relative}".encode("utf-8"))
    if records:
        git("update-index", "-z", "--index-info", data=b"\0".join(records) + b"\0")
    tree = git("write-tree")
    return git("commit-tree", tree, "-p", base, "-m", "aiworkhub semantic revalidation")


def _correction_proof(
    workspace: WorkerWorkspace,
    repo: Path,
    candidate: list[str],
    paths: list[str],
    originals: Mapping[str, Any],
) -> dict[str, Any]:
    """The selector's answer for exactly a correction's lines, on complete trees.

    Two synthetic commits of canonical ``HEAD`` (plus its uncommitted delta) hold
    the validated candidate and the corrected one, so the diff is only the
    correction and the import graph is the whole tree, never the sparse worktree.
    """
    from .promotion_merge import plan_merges

    subject: dict[str, Any] = {
        "trigger": SEMANTIC_TRIGGER_MANAGER_CORRECTION,
        "candidate": candidate,
        "paths": paths,
    }
    if not paths:
        return _unproven(subject, "no_changed_paths")
    if plan_merges(workspace, candidate):
        return _unproven(subject, "candidate_merge_present")
    head = _worker_workspace._run(["git", "rev-parse", "--verify", "HEAD^{commit}"], cwd=repo)
    if head.returncode != 0:
        return _unproven(subject, "canonical_head_unknown")
    base = head.stdout.strip()
    worktree, canonical = Path(workspace.path).resolve(), Path(repo).resolve()
    candidate_set, corrected = set(candidate), set(paths)
    delta = [
        relative
        for relative in _worker_workspace._canonical_worktree_delta_paths(repo)
        if relative not in candidate_set and relative not in corrected
    ]
    if len(candidate_set | corrected) + len(delta) > SEMANTIC_PATH_LIMIT:
        return _unproven(subject, "changed_paths_over_limit")

    read = _semantic_read

    shared = {relative: read(canonical, relative) for relative in delta}
    before = {
        **shared,
        # A corrected path outside the candidate held canonical bytes when validated.
        **{relative: read(canonical, relative) for relative in corrected - candidate_set},
        **{
            relative: (
                bytes(originals[relative]) if relative in originals else read(worktree, relative)
            )
            for relative in candidate_set
        },
    }
    after = {
        **shared,
        **{relative: read(worktree, relative) for relative in candidate_set | corrected},
    }
    pre, post = _semantic_commits(repo, base, (before, after), request_id=workspace.request_id)
    return semantic_selection_proof(repo, pre, head=post, paths=paths)


def _semantic_read(root: Path, relative: str) -> bytes | None:
    """``relative``'s bytes under ``root``; ``None`` when absent; refused when unconfined."""
    target = _confined_candidate_path(root, relative)
    if target is None:
        raise WorkspaceError(f"semantic_path_unconfined:{relative[:200]}")
    return target.read_bytes() if target.is_file() else None


def _semantic_commits(
    repo: Path,
    base: str,
    trees: Iterable[Mapping[str, bytes | None]],
    *,
    request_id: Any,
) -> list[str]:
    """One synthetic commit of ``base`` per entry mapping, in order."""
    # Request-scoped scratch inside the repository runtime, never system temp.
    scratch_root = Path(repo).resolve() / ".aiworkhub" / "runtime" / "tmp"
    scratch_root.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(
        prefix=f"semantic-{str(request_id)[:64]}-", dir=scratch_root
    ) as scratch:
        return [_semantic_commit(repo, base, entries, Path(scratch)) for entries in trees]


def _head_move_proof(
    workspace: WorkerWorkspace,
    repo: Path,
    pinned_head: str,
    drift: Iterable[str],
    candidate: Iterable[str],
) -> dict[str, Any]:
    """The selector's answer for a HEAD move, measured on the combined tree.

    The validated rows ran on canonical plus the candidate, so the selector must
    see both: ``head`` is a synthetic commit of the moved canonical ``HEAD``, its
    uncommitted delta and the candidate's bytes, diffed from ``pinned_head`` over
    the drifted and the candidate paths.  A test reaching a candidate-changed
    function (which may now call drifted code the recorder never saw it reach) is
    therefore selected exactly like one reaching a drifted function.
    """
    from .promotion_merge import plan_merges

    drifted = sorted({str(path).replace("\\", "/") for path in drift})
    candidate_list = sorted({str(path).replace("\\", "/") for path in candidate})
    subject: dict[str, Any] = {
        "trigger": SEMANTIC_TRIGGER_HEAD_MOVE,
        "pinned_head": pinned_head,
        "drift": drifted,
        "candidate": candidate_list,
    }
    try:
        if not pinned_head:
            return _unproven(subject, "selector_base_unknown")
        if not drifted:
            return _unproven(subject, "no_changed_paths")
        candidate_set = set(candidate_list)
        overlap = sorted(candidate_set.intersection(drifted))
        if overlap:
            # The combined tree is a merge the worktree bytes do not hold.
            return _unproven(subject, f"candidate_path_drifted:{overlap[0]}")
        if candidate_list and plan_merges(workspace, candidate_list):
            return _unproven(subject, "candidate_merge_present")
        head = _worker_workspace._run(
            ["git", "rev-parse", "--verify", "HEAD^{commit}"], cwd=repo
        )
        if head.returncode != 0:
            return _unproven(subject, "canonical_head_unknown")
        delta = [
            relative
            for relative in _worker_workspace._canonical_worktree_delta_paths(repo)
            if relative not in candidate_set
        ]
        if len(candidate_set) + len(delta) > SEMANTIC_PATH_LIMIT:
            return _unproven(subject, "changed_paths_over_limit")
        worktree, canonical = Path(workspace.path).resolve(), Path(repo).resolve()
        entries = {
            **{relative: _semantic_read(canonical, relative) for relative in delta},
            **{relative: _semantic_read(worktree, relative) for relative in candidate_list},
        }
        (combined,) = _semantic_commits(
            repo, head.stdout.strip(), (entries,), request_id=workspace.request_id
        )
    except Exception as exc:  # noqa: BLE001 -- no combined tree, no proof
        return _unproven(subject, f"combined_tree_unavailable:{type(exc).__name__}")
    return semantic_selection_proof(
        Path(repo), pinned_head, head=combined, paths=sorted(candidate_set.union(drifted))
    )


def correction_semantic_reuse(
    workspace: WorkerWorkspace,
    authority: Mapping[str, Any],
    finalizer: Mapping[str, Any] | None,
    *,
    identity: Any,
    candidate: Iterable[str],
    correction_paths: Iterable[str],
    originals: Mapping[str, Any],
    canonical_root: Path,
) -> dict[str, Any] | None:
    """Per-row decisions for a manager correction over the finalizer's passing rows.

    ``None`` -- today's full run -- unless the finalizer record is the exact tree
    the correction started from: ``identity`` is the combined-tree identity taken
    before the corrected bytes were written.
    """
    commands = declared_validation_commands(authority)
    if not commands or identity is None:
        return None
    matched = _reusable_finalizer_rows(
        finalizer, identity=identity, workspace=workspace, command_count=len(commands)
    )
    if matched is None:
        return None
    candidate_list = sorted({str(value) for value in candidate})
    paths = sorted({str(value) for value in correction_paths})
    try:
        proof = _correction_proof(
            workspace, Path(canonical_root), candidate_list, paths, originals
        )
    except Exception as exc:  # noqa: BLE001 -- any doubt runs every row
        proof = _unproven(
            {"trigger": SEMANTIC_TRIGGER_MANAGER_CORRECTION, "paths": paths},
            f"selector_error:{type(exc).__name__}",
        )
    return semantic_row_reuse(
        commands, matched[0], proof, trigger=SEMANTIC_TRIGGER_MANAGER_CORRECTION,
        native=_semantic_native_proof(
            Path(canonical_root), commands, paths,
            worktree=getattr(workspace, "path", None),
            worktree_paths=paths,
            identity=identity,
        ),
    )


def _drifted_finalizer_base(
    recorded: Mapping[str, Any], identity: Any, candidate: Iterable[str]
) -> str | None:
    """The commit the finalizer's rows ran on, when only canonical can have moved since.

    The uncorrected candidate, the commands, the toolchain, the route and the
    interpreter must be the recorded ones, and the recorded tree must hold no
    uncommitted canonical path: the bytes of one are not recorded, so no diff can
    show what changed in it.  ``None`` for anything else, and for an older record
    without these facts.
    """
    base = recorded.get("snapshot_base_oid")
    inputs = getattr(identity, "run_inputs", None)
    if (
        not isinstance(base, str)
        or not _OID.fullmatch(base)
        or recorded.get("tree_identity_head_oid") != base
        or not isinstance(inputs, str)
        or recorded.get("tree_identity_run_inputs_sha256") != inputs
    ):
        return None
    combined = recorded.get("combined_tree")
    delta = combined.get("canonical_delta_paths") if isinstance(combined, Mapping) else None
    if not isinstance(delta, (list, tuple)) or set(delta) - set(candidate):
        return None
    return base


def _drift_correction_proof(
    workspace: WorkerWorkspace,
    repo: Path,
    base: str,
    drift: Iterable[str],
    candidate: list[str],
    paths: list[str],
    originals: Mapping[str, Any],
) -> dict[str, Any]:
    """One proof over canonical drift, the candidate and a correction together.

    The HEAD-move proof diffs the finalizer's ``base`` against the accept tree, so
    it sees the drift and every candidate or corrected line that still differs from
    canonical.  A correction that puts a candidate line back to its canonical bytes
    is absent from that diff although the finalizer ran the other bytes: the
    correction proof supplies those lines.  Both must hold; the selections unite.
    """
    moved = _head_move_proof(workspace, repo, base, drift, {*candidate, *paths})
    if moved.get("ok") is not True:
        return moved
    corrected = _correction_proof(workspace, repo, candidate, paths, originals)
    if corrected.get("ok") is not True:
        return corrected
    return {
        "ok": True,
        "reason": "selector_proved",
        **{
            key: sorted({*moved[key], *corrected[key]}) for key in ("selected", "changed_paths")
        },
        "recorded_tests": sorted({*moved["recorded_tests"]} & {*corrected["recorded_tests"]}),
        "selector_digest": _semantic_digest({
            "trigger": SEMANTIC_TRIGGER_DRIFT_PLUS_CORRECTION,
            "drift": moved["selector_digest"],
            "correction": corrected["selector_digest"],
        }),
    }


def drift_correction_semantic_reuse(
    workspace: WorkerWorkspace,
    authority: Mapping[str, Any],
    finalizer: Mapping[str, Any] | None,
    *,
    identity: Any,
    candidate: Iterable[str],
    correction_paths: Iterable[str],
    originals: Mapping[str, Any],
    canonical_root: Path,
) -> dict[str, Any] | None:
    """NF-2026-02826: per-row decisions when canonical moved AND a correction landed.

    ``None`` -- today's full run -- unless the finalizer's passing rows ran on a
    known commit that the accept tree differs from only by canonical drift and the
    correction.  ``identity`` is the combined-tree identity taken before the
    corrected bytes were written.  The decisions name the canonical state they were
    proven on, so a canonical that moves again before the run voids them.
    """
    commands = declared_validation_commands(authority)
    passing = _passing_finalizer_rows(
        finalizer, workspace=workspace, command_count=len(commands)
    )
    if not commands or passing is None:
        return None
    recorded, rows = passing
    candidate_list = sorted({str(value) for value in candidate})
    paths = sorted({str(value) for value in correction_paths})
    base = _drifted_finalizer_base(recorded, identity, candidate_list)
    if base is None:
        return None
    repo = Path(canonical_root)
    committed = committed_delta_paths(repo, base, getattr(identity, "head_oid", None))
    if committed is None:
        return None
    drift = committed.union(_worker_workspace._canonical_worktree_delta_paths(repo))
    if not drift:
        return None  # the identity missed for a reason that is not drift
    try:
        proof = _drift_correction_proof(
            workspace, repo, base, drift, candidate_list, paths, originals
        )
    except Exception as exc:  # noqa: BLE001 -- any doubt runs every row
        proof = _unproven(
            {"trigger": SEMANTIC_TRIGGER_DRIFT_PLUS_CORRECTION, "paths": paths},
            f"selector_error:{type(exc).__name__}",
        )
    reuse = semantic_row_reuse(
        commands, rows, proof, trigger=SEMANTIC_TRIGGER_DRIFT_PLUS_CORRECTION,
        native=_semantic_native_proof(
            repo, commands, {*drift, *candidate_list, *paths},
            worktree=getattr(workspace, "path", None),
            worktree_paths={*candidate_list, *paths},
            identity=identity,
        ),
    )
    reuse[SEMANTIC_ROW_REUSE_KEY][_SEMANTIC_CANONICAL_PIN_KEY] = getattr(
        identity, "canonical", None
    )
    return reuse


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
