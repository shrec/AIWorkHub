from __future__ import annotations

import ast
import fnmatch
import hashlib
import importlib.util
import io
import json
import math
import os
import posixpath
import re
import shlex
import shutil
import stat
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from os import environ as _process_environ, pathsep as _pathsep
from pathlib import Path, PureWindowsPath
from types import MappingProxyType
from typing import Any, Iterable, Mapping, Sequence

from . import (
    eval_artifact_gate,
    evidence_levels,
    fit_provenance_gate,
    host_heavy_slots,
    known_bug_scanner,
    msbuild_project_check,
    parallelism,
    platform_io,
    quality_review,
    quality_reviewer,
    runtime_temp,
    timeout_settings,
)

# ---------------------------------------------------------------------------
# 0.6.30 Quality Evidence Engine foundation.
#
# Detects repo languages/tools from known manifests/configs using bounded
# exact paths, builds a zero-config deterministic profile from
# already-installed/declared commands only, and never installs anything.
# Every check normalizes into one canonical evidence schema so downstream
# adapters (SARIF/JUnit/coverage/benchmark/AI-reviewer) and the risk-based
# optional-gate policy share one shape. Fail-closed on malformed config;
# commands only ever run as argv arrays (shell=False), never as strings.
# ---------------------------------------------------------------------------

SCHEMA_ID = "aiworkhub.quality_evidence.v1"
VERDICT_SCHEMA_ID = "aiworkhub.quality_verdict.v2"
BEHAVIORAL_GATE_SCHEMA_ID = "aiworkhub.behavioral_quality_gate.v1"
# NF-2026-02620: a role row deferred to the host stage, the gate reason while
# any role still waits for it, and the reason once the host measured it red.
BEHAVIORAL_PENDING_HOST_MEASUREMENT = "pending_host_measurement"
BEHAVIORAL_PENDING_REASON_PREFIX = "behavioral_evidence_pending_host_measurement:"
BEHAVIORAL_HOST_FAILED_REASON_PREFIX = "behavioral_evidence_host_failed:"

STATUS_PASSED = "passed"
STATUS_FAILED = "failed"
STATUS_NOT_AVAILABLE = "not_available"
STATUS_SKIPPED = "skipped"
STATUS_REVIEWER_COULD_NOT_INSPECT = "reviewer_could_not_inspect"
# Every status the deterministic fold can write into a lens row is enumerated
# here once, and VALID_STATUSES is derived from that single tuple. The fold
# assigns reviewer_could_not_inspect to a lens whose dispatched reviewer was
# blind (see fold_quality_verdict); omitting it from VALID_STATUSES -- as the
# hand-written set did -- made the module reject a row its own verdict
# legitimately produced. Deriving the set from LENS_STATUSES keeps the validity
# vocabulary and the fold's writable vocabulary from drifting apart again, and
# quality_verdict_contract() publishes this exact set rather than a second copy.
LENS_STATUSES = (
    STATUS_SKIPPED,
    STATUS_PASSED,
    STATUS_FAILED,
    STATUS_NOT_AVAILABLE,
    STATUS_REVIEWER_COULD_NOT_INSPECT,
)
VALID_STATUSES = frozenset(LENS_STATUSES)

LENS_CORRECTNESS = "correctness"
LENS_DOES_IT_RUN = "does_it_run"
LENS_TEST_ADEQUACY = "test_adequacy"
LENS_SECURITY = "security"
LENS_CODE_QUALITY = "code_quality"
LENS_REQUIREMENTS_SCOPE = "requirements_scope"
QUALITY_LENSES = (
    LENS_CORRECTNESS,
    LENS_DOES_IT_RUN,
    LENS_TEST_ADEQUACY,
    LENS_SECURITY,
    LENS_CODE_QUALITY,
    LENS_REQUIREMENTS_SCOPE,
)
JUDGMENT_LENSES = frozenset({LENS_CORRECTNESS, LENS_SECURITY, LENS_CODE_QUALITY})

SEVERITY_CRITICAL = "critical"
SEVERITY_HIGH = "high"
SEVERITY_MEDIUM = "medium"
SEVERITY_LOW = "low"
VALID_SEVERITIES = frozenset(
    {SEVERITY_CRITICAL, SEVERITY_HIGH, SEVERITY_MEDIUM, SEVERITY_LOW}
)
BLOCKING_SEVERITIES = frozenset({SEVERITY_CRITICAL, SEVERITY_HIGH})
NON_DISMISSABLE_SEVERITIES = frozenset({SEVERITY_CRITICAL})
# NF-2026-02530: THE policy for which CONFIRMED reviewer finding a
# ``manager_correction`` may lift, by lens and then severity. Each correctable
# severity maps to the extra manager confirmation it needs:
# ``CORRECTION_REQUIRES_NOTHING`` or ``CORRECTION_REQUIRES_CONFIRM_HIGH_RISK``
# (the accept's own ``confirm_high_risk``). Fail closed: a lens or a severity
# absent here -- CRITICAL on every lens, any lens not listed -- is never
# correctable, and an unknown requirement value is never satisfied.
# ``process_launcher_accept_review.validate_manager_correction`` is the only
# enforcer and reads only this table; the accept_review docstring and the
# review packet's ``decision`` render it through
# :func:`manager_correction_policy_rows` / :func:`manager_correction_policy_text`.
# The table's id as refusals, the accept_review docstring and every
# findings-bearing review_packet.decision name it. Kept short on purpose: the
# decision is never dropped, so each byte here is paid by every bounded packet.
MANAGER_CORRECTABLE_LENS_SEVERITIES_ID = "correctable_lenses"
CORRECTION_REQUIRES_NOTHING = ""
CORRECTION_REQUIRES_CONFIRM_HIGH_RISK = "confirm_high_risk"
MANAGER_CORRECTABLE_LENS_SEVERITIES: Mapping[str, Mapping[str, str]] = MappingProxyType(
    {
        LENS_CORRECTNESS: MappingProxyType(
            {
                SEVERITY_LOW: CORRECTION_REQUIRES_NOTHING,
                SEVERITY_MEDIUM: CORRECTION_REQUIRES_NOTHING,
                # NF-2026-01105: a confirmed HIGH correctness finding.
                SEVERITY_HIGH: CORRECTION_REQUIRES_NOTHING,
            }
        ),
        LENS_SECURITY: MappingProxyType(
            {
                SEVERITY_LOW: CORRECTION_REQUIRES_NOTHING,
                SEVERITY_MEDIUM: CORRECTION_REQUIRES_NOTHING,
                SEVERITY_HIGH: CORRECTION_REQUIRES_CONFIRM_HIGH_RISK,
            }
        ),
        LENS_CODE_QUALITY: MappingProxyType(
            {
                SEVERITY_LOW: CORRECTION_REQUIRES_NOTHING,
                SEVERITY_MEDIUM: CORRECTION_REQUIRES_NOTHING,
            }
        ),
    }
)


def manager_correction_policy_rows() -> list[dict[str, Any]]:
    """``MANAGER_CORRECTABLE_LENS_SEVERITIES`` as JSON-ready rows, one per lens.

    Each row is ``{"lens", "severities", "requires"}``: the correctable
    severities in table order and, for each one needing a confirmation, the
    accept argument that supplies it. Rendered, never restated.
    """
    return [
        {
            "lens": lens,
            "severities": list(severities),
            "requires": {
                severity: requirement
                for severity, requirement in severities.items()
                if requirement != CORRECTION_REQUIRES_NOTHING
            },
        }
        for lens, severities in MANAGER_CORRECTABLE_LENS_SEVERITIES.items()
    ]


def manager_correction_policy_text() -> str:
    """One prose line of :func:`manager_correction_policy_rows` for docstrings."""
    parts = []
    for row in manager_correction_policy_rows():
        labels = [
            f"{severity} (only with {row['requires'][severity]}=true)"
            if severity in row["requires"]
            else severity
            for severity in row["severities"]
        ]
        parts.append(f"{row['lens']}: {', '.join(labels)}")
    return (
        "; ".join(parts)
        + "; any other lens or severity (critical included): never"
        + f" (policy {MANAGER_CORRECTABLE_LENS_SEVERITIES_ID})"
    )


FINDING_DISPOSITION_DEFECT = "defect"
FINDING_DISPOSITION_OBSERVATION = "observation"
FINDING_DISPOSITION_PROCESS_LIMIT = "process_limit"
VALID_FINDING_DISPOSITIONS = frozenset({
    FINDING_DISPOSITION_DEFECT,
    FINDING_DISPOSITION_OBSERVATION,
    FINDING_DISPOSITION_PROCESS_LIMIT,
})

WORK_KIND_GENERIC = "generic"
WORK_KIND_BUGFIX = "bugfix"
WORK_KIND_REFACTOR = "refactor"
WORK_KIND_PERFORMANCE = "performance"
WORK_KIND_SECURITY = "security"
WORK_KIND_DATA_ML = "data_ml"
WORK_KINDS = (
    WORK_KIND_GENERIC,
    WORK_KIND_BUGFIX,
    WORK_KIND_REFACTOR,
    WORK_KIND_PERFORMANCE,
    WORK_KIND_SECURITY,
    WORK_KIND_DATA_ML,
)

VALIDATION_ROLE_GENERIC = "generic"
VALIDATION_ROLE_REPRODUCTION = "reproduction"
VALIDATION_ROLE_REGRESSION = "regression"
VALIDATION_ROLE_PARITY = "parity"
VALIDATION_ROLE_BASELINE = "baseline"
VALIDATION_ROLE_DELTA = "delta"
VALIDATION_ROLE_NEGATIVE_FIXTURE = "negative_fixture"
VALIDATION_ROLE_SCHEMA = "schema"
VALIDATION_ROLE_DISTRIBUTION = "distribution"
VALIDATION_ROLE_SUITE_VS_BASE = "suite_vs_base"
VALIDATION_ROLES = (
    VALIDATION_ROLE_GENERIC,
    VALIDATION_ROLE_REPRODUCTION,
    VALIDATION_ROLE_REGRESSION,
    VALIDATION_ROLE_PARITY,
    VALIDATION_ROLE_BASELINE,
    VALIDATION_ROLE_DELTA,
    VALIDATION_ROLE_NEGATIVE_FIXTURE,
    VALIDATION_ROLE_SCHEMA,
    VALIDATION_ROLE_DISTRIBUTION,
    VALIDATION_ROLE_SUITE_VS_BASE,
)
_REQUIRED_BEHAVIORAL_ROLES: dict[str, tuple[str, ...]] = {
    WORK_KIND_BUGFIX: (
        VALIDATION_ROLE_REPRODUCTION,
        VALIDATION_ROLE_REGRESSION,
    ),
    WORK_KIND_REFACTOR: (VALIDATION_ROLE_PARITY,),
    WORK_KIND_PERFORMANCE: (
        VALIDATION_ROLE_BASELINE,
        VALIDATION_ROLE_DELTA,
    ),
    WORK_KIND_SECURITY: (VALIDATION_ROLE_NEGATIVE_FIXTURE,),
    WORK_KIND_DATA_ML: (
        VALIDATION_ROLE_SCHEMA,
        VALIDATION_ROLE_DISTRIBUTION,
    ),
}
VALIDATION_ROLE_SEPARATOR = "+"


def validation_role_parts(role: Any) -> tuple[str, ...]:
    """The validation roles one declared role names, in declaration order.

    ``"reproduction+regression"`` names both roles, so one command can serve
    as the reproduction and the regression check; a single role returns a
    1-tuple. Every role match (task creation, preflight, the behavioral gate)
    goes through this one splitter. An empty, unknown or repeated part, or
    ``generic`` combined with anything, is refused with
    ``invalid_validation_role``.
    """

    text = str(role or "").strip().lower()
    parts = tuple(part.strip() for part in text.split(VALIDATION_ROLE_SEPARATOR))
    if (
        any(part not in VALIDATION_ROLES for part in parts)
        or len(set(parts)) != len(parts)
        or (len(parts) > 1 and VALIDATION_ROLE_GENERIC in parts)
    ):
        raise ValueError("invalid_validation_role")
    return parts


def _combined_role_hint(kind: str, required: tuple[str, ...]) -> str:
    """The refusal suffix naming the fix shape for the work_kind's contract.

    A contract requiring more than one role gets a hint. Where one command may
    serve both roles, the combined form ``reproduction+regression`` is the
    spelling ``validation_role_parts`` already accepts. A performance contract
    can never be combined -- a baseline+delta command would measure itself
    against itself -- so its hint names two commands, each printing exactly one
    ``AIWORKHUB_METRIC`` line, run with ``-s`` so pytest does not capture it.
    """

    if len(required) <= 1:
        return ""
    if kind == WORK_KIND_PERFORMANCE:
        return (
            ":hint=declare_two_commands=baseline,delta"
            ":each_prints_one=AIWORKHUB_METRIC_line:run_with=-s"
        )
    return ":hint=one_command_may_declare=" + VALIDATION_ROLE_SEPARATOR.join(required)


_PERFORMANCE_METRIC_PREFIX = "AIWORKHUB_METRIC:"
_PERFORMANCE_METRIC_MAX_PAYLOAD_BYTES = 2048
_PERFORMANCE_METRIC_MAX_NAME_BYTES = 128
_PERFORMANCE_METRIC_MAX_UNIT_BYTES = 64

# NF-2026-02525: the one description of the performance receipt. Every
# performance_metric_* refusal of a read metric line (all but the bare
# stdout_truncated token) and the performance worker prompt render it;
# nothing restates it. Kept compact so a refusal carrying it still fits the
# 300-char window of ``behavioral_gate_failed:<reason>``.
PERFORMANCE_METRIC_RECEIPT_SCHEMA = (
    f"1 stdout line {_PERFORMANCE_METRIC_PREFIX} "
    f'{{"metric":str<={_PERFORMANCE_METRIC_MAX_NAME_BYTES}B'
    f',"unit":str<={_PERFORMANCE_METRIC_MAX_UNIT_BYTES}B'
    ',"value":finite>=0'
    ',"direction":"lower"|"higher"(delta)'
    ',"max_regression_percent":0-100(delta,opt)}'
    f" per baseline/delta command, <={_PERFORMANCE_METRIC_MAX_PAYLOAD_BYTES}B, pytest -s"
)


def _performance_metric_refusal(reason: str, role: str, **details: object) -> ValueError:
    """A performance refusal: the stable reason token first, then role, details, schema."""

    detail = "".join(f":{key}={value}" for key, value in details.items())
    return ValueError(
        f"{reason}:role={role or 'unknown'}{detail}"
        f":expected={PERFORMANCE_METRIC_RECEIPT_SCHEMA}"
    )


def _work_kind_token(work_kind: Any) -> str:
    """The one spelling rule for a declared work_kind (validated by the caller)."""

    return str(work_kind or WORK_KIND_GENERIC).strip().lower()


def render_performance_metric_receipt_block(work_kind: Any) -> str:
    """The worker-prompt block for a work_kind=performance card, else ``""``.

    The caller renders it after TASK_CONTRACT_JSON, never inside the stable
    task-independent prefix, so the provider prefix cache is not split.
    """

    if _work_kind_token(work_kind) != WORK_KIND_PERFORMANCE:
        return ""
    return (
        "\n\nPERFORMANCE_METRIC_RECEIPT (work_kind performance; the behavioral "
        "gate refuses validation without it): each of the baseline and delta "
        "validation commands must itself print "
        + PERFORMANCE_METRIC_RECEIPT_SCHEMA
    )

RISK_LOW = "low"
RISK_MEDIUM = "medium"
RISK_HIGH = "high"
RISK_CRITICAL = "critical"
RISK_TIERS = (RISK_LOW, RISK_MEDIUM, RISK_HIGH, RISK_CRITICAL)
_RISK_RANK = {tier: index for index, tier in enumerate(RISK_TIERS)}
PROTECTED_PATH_SIGNAL = "protected_path"
_RISK_SIGNAL_FLOORS = {
    "code_change": RISK_MEDIUM,
    "missing_validation": RISK_HIGH,
    "public_api": RISK_MEDIUM,
    "combined_change": RISK_MEDIUM,
    "authority_boundary": RISK_HIGH,
    "concurrency": RISK_HIGH,
    "destructive_change": RISK_HIGH,
    "schema_migration": RISK_HIGH,
    "security_sensitive": RISK_HIGH,
    "release": RISK_CRITICAL,
    # A candidate that weakens its own declared quality policy cannot thereby
    # lower its own acceptance bar: the observed weakening floors the tier high.
    "quality_policy_self_weakened": RISK_HIGH,
    # NF-2026-02474: a change to the mechanical layer's own enforcement code,
    # agent instructions or dependency manifests (protected_paths_gate) is
    # reviewed by the high-risk lens pair, never by a cheaper tier.
    PROTECTED_PATH_SIGNAL: RISK_HIGH,
}

QUALITY_POLICY_SELF_WEAKENED_SIGNAL = "quality_policy_self_weakened"

_SOURCE_CODE_SUFFIXES = frozenset({
    ".bash", ".c", ".cc", ".cjs", ".cpp", ".cs", ".go", ".h", ".hpp",
    ".java", ".js", ".jsx", ".kt", ".mjs", ".php", ".ps1", ".py", ".pyi",
    ".rb", ".rs", ".sh", ".swift", ".ts", ".tsx", ".zsh",
})
# Basename-stem words that mark a "token" file as a model-usage meter, not an
# auth token. Only the basename is consulted (see derive_risk_signals): a
# directory such as accounting/ or telemetry/ never excludes an auth token file.
_TOKEN_USAGE_METER_WORDS = frozenset({
    "usage", "meter", "meters", "metering", "count", "counter", "counters",
    "counts", "budget", "budgets",
})


def normalize_behavioral_contract(
    work_kind: Any,
    validation_commands: Iterable[Any],
    validation_roles: Iterable[Any] | None,
    *,
    enforce_performance_roles: bool = True,
) -> tuple[str, list[str]]:
    """Validate the manager-declared behavioral evidence contract.

    The task title, objective, and worker prose are deliberately ignored.
    Specialized work must declare exact evidence roles aligned one-to-one
    with the already-authorized validation commands.  This lets task creation
    fail before provider spend and keeps the eventual completion verdict tied
    to deterministic command receipts rather than a model's self-assessment.

    This is the one role rule task_create, needfix_convert (and its preview)
    and the validation amendment replace path all share. For
    ``work_kind=performance`` it also refuses, with
    ``performance_validation_roles_combined``, a command whose role combines
    baseline and delta and any contract without exactly one baseline-role and
    one delta-role command (NF-2026-02616); the finalize gate passes
    ``enforce_performance_roles=False`` and keeps its own
    ``performance_metric_role_duplicate`` check.
    """

    kind = _work_kind_token(work_kind)
    if kind not in WORK_KINDS:
        raise ValueError("invalid_work_kind")
    commands = list(validation_commands)
    raw_roles = [] if validation_roles is None else list(validation_roles)
    if not raw_roles:
        roles = [VALIDATION_ROLE_GENERIC for _ in commands]
    else:
        if len(raw_roles) != len(commands):
            required = _REQUIRED_BEHAVIORAL_ROLES.get(kind, ())
            raise ValueError(
                "validation_roles_length_mismatch:"
                f"expected={len(commands)}:supplied={len(raw_roles)}:"
                f"required={','.join(required) or 'none'}"
                + _combined_role_hint(kind, required)
            )
        roles = [
            VALIDATION_ROLE_SEPARATOR.join(validation_role_parts(value))
            for value in raw_roles
        ]
    required = _REQUIRED_BEHAVIORAL_ROLES.get(kind, ())
    covered = {part for role in roles for part in validation_role_parts(role)}
    missing = [role for role in required if role not in covered]
    if missing:
        raise ValueError(
            "behavioral_validation_roles_missing:"
            + ",".join(missing)
            + _combined_role_hint(kind, required)
        )
    if enforce_performance_roles and kind == WORK_KIND_PERFORMANCE:
        role_parts = [validation_role_parts(role) for role in roles]
        baselines = sum(VALIDATION_ROLE_BASELINE in parts for parts in role_parts)
        deltas = sum(VALIDATION_ROLE_DELTA in parts for parts in role_parts)
        if (
            any(
                VALIDATION_ROLE_BASELINE in parts and VALIDATION_ROLE_DELTA in parts
                for parts in role_parts
            )
            or baselines != 1
            or deltas != 1
        ):
            raise ValueError(
                "performance_validation_roles_combined"
                + _combined_role_hint(kind, required)
            )
    return kind, roles


BEHAVIORAL_HOST_ONLY_PERFORMANCE_REFUSAL = "behavioral_host_only_performance_unsupported"


def behavioral_contract_rows(card: Mapping[str, Any]) -> list[Any]:
    """The rows *card*'s ``validation_roles`` describe (NF-2026-03072).

    The card's ``validation`` commands; or, on a host-commands-only card (no
    validation row, a non-empty ``host_commands`` list), each host argv joined
    with :func:`shlex.join`, so roles align one-to-one with ``host_commands``.
    A malformed host argv list yields no rows, so declared roles fail closed
    on length. ``work_kind=performance`` on a host-only card raises
    ``ValueError(BEHAVIORAL_HOST_ONLY_PERFORMANCE_REFUSAL)``: a host row
    carries no metric receipt. Every caller of
    :func:`normalize_behavioral_contract` that reads a card or a create/convert
    request passes its commands through this.
    """
    validation = list(card.get("validation") or [])
    if validation:
        return validation
    host = card.get("host_commands")
    if not isinstance(host, (list, tuple)) or not host:
        return []
    if not all(
        isinstance(argv, (list, tuple))
        and bool(argv)
        and all(isinstance(token, str) for token in argv)
        for argv in host
    ):
        return []
    if _work_kind_token(card.get("work_kind")) == WORK_KIND_PERFORMANCE:
        raise ValueError(BEHAVIORAL_HOST_ONLY_PERFORMANCE_REFUSAL)
    return [shlex.join(list(argv)) for argv in host]


def _validation_receipt_passed(receipt: Mapping[str, Any]) -> bool:
    return (
        receipt.get("timed_out") is not True
        and receipt.get("returncode") == 0
    )


def _merge_stdout_windows(head: str, tail: str) -> str:
    """Reconstruct one non-truncated stdout from its head and tail windows.

    When a capture is not truncated the head and tail windows describe the same
    complete output and may overlap.  Naive concatenation would then repeat the
    overlapping region -- and any metric line inside it -- producing a false
    "receipt_invalid" rejection from the exactly-one-candidate rule below.
    Merge on the longest suffix of ``head`` that is a prefix of ``tail`` so each
    line is contributed exactly once; genuinely disjoint windows still join.
    """

    if not tail or head == tail:
        return head or tail
    if not head:
        return tail
    if tail in head:
        return head
    if head in tail:
        return tail
    max_overlap = min(len(head), len(tail))
    for size in range(max_overlap, 0, -1):
        if head[-size:] == tail[:size]:
            return head + tail[size:]
    return head + "\n" + tail


def _performance_metric(receipt: Mapping[str, Any], role: str = "") -> dict[str, Any]:
    """Extract one bounded machine-readable metric from validation stdout.

    Each refusal of a read metric line keeps its stable reason token first and
    then names the validation ``role``, the count or field at fault, and the
    receipt schema. ``performance_metric_stdout_truncated`` stays a bare token:
    no metric line was read, and callers pin that exact reason.
    """

    if receipt.get("stdout_truncated"):
        raise ValueError("performance_metric_stdout_truncated")
    head = str(receipt.get("stdout_head") or "")
    tail = str(receipt.get("stdout_tail") or "")
    text = _merge_stdout_windows(head, tail)
    candidates = []
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if line.startswith(_PERFORMANCE_METRIC_PREFIX):
            candidates.append(line[len(_PERFORMANCE_METRIC_PREFIX):].strip())
    if len(candidates) != 1:
        raise _performance_metric_refusal(
            "performance_metric_receipt_invalid", role, found=len(candidates)
        )
    payload_bytes = len(candidates[0].encode("utf-8"))
    if payload_bytes > _PERFORMANCE_METRIC_MAX_PAYLOAD_BYTES:
        raise _performance_metric_refusal(
            "performance_metric_receipt_invalid",
            role,
            found=1,
            payload_bytes=payload_bytes,
        )
    try:
        payload = json.loads(candidates[0])
    except json.JSONDecodeError as exc:
        raise _performance_metric_refusal("performance_metric_json_invalid", role) from exc
    if not isinstance(payload, dict):
        raise _performance_metric_refusal("performance_metric_object_required", role)
    metric = str(payload.get("metric") or "").strip()
    unit = str(payload.get("unit") or "").strip()
    value = payload.get("value")
    if not metric or len(metric.encode("utf-8")) > _PERFORMANCE_METRIC_MAX_NAME_BYTES:
        raise _performance_metric_refusal("performance_metric_name_invalid", role, field="metric")
    if not unit or len(unit.encode("utf-8")) > _PERFORMANCE_METRIC_MAX_UNIT_BYTES:
        raise _performance_metric_refusal("performance_metric_unit_invalid", role, field="unit")
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise _performance_metric_refusal("performance_metric_value_invalid", role, field="value")
    numeric = float(value)
    if not math.isfinite(numeric) or numeric < 0:
        raise _performance_metric_refusal("performance_metric_value_invalid", role, field="value")
    return {**payload, "metric": metric, "unit": unit, "value": numeric}


_PYTEST_EXECUTABLE_NAMES = frozenset({"pytest", "pytest.exe", "py.test"})
_PYTEST_TALLY_WORD = (
    r"(?:passed|failed|skipped|xfailed|xpassed|deselected|errors?|warnings?)"
)
_PYTEST_SUMMARY_RE = re.compile(
    r"^=*\s*(?P<groups>\d+ " + _PYTEST_TALLY_WORD
    + r"(?:, \d+ " + _PYTEST_TALLY_WORD + r")*)"
    r" in \d+(?:\.\d+)?s(?: \(\d+:\d{2}:\d{2}\))?\s*=*$"
)


def _is_pytest_command(command: str) -> bool:
    """True when *command* runs pytest (a ``pytest`` token or a pytest executable)."""
    return any(
        token == "pytest"
        or posixpath.basename(token.replace("\\", "/")) in _PYTEST_EXECUTABLE_NAMES
        for token in (raw.strip("\"'") for raw in command.split())
    )


def _pytest_tally(receipt: Mapping[str, Any]) -> dict[str, int] | None:
    """Parse the final pytest summary line of a pytest validation receipt.

    Limits: a receipt without a parsable summary keeps returncode semantics
    (None). The tally comes from candidate-visible stdout, so it guards
    accidental emptiness (e.g. an environment-wide skip) and is not an
    anti-forgery control. An xfail-only run executed no passing test and is
    unmeasured by design; an xpassed test ran and counts as measured.
    """

    command = str(receipt.get("declared_command") or receipt.get("command") or "")
    if not _is_pytest_command(command):
        return None
    head = str(receipt.get("stdout_head") or "")
    tail = str(receipt.get("stdout_tail") or "")
    text = _merge_stdout_windows(head, tail)
    summary: str | None = None
    for raw_line in text.splitlines():
        match = _PYTEST_SUMMARY_RE.match(raw_line.strip())
        if match is not None:
            summary = match.group("groups")
    if summary is None:
        return None
    tally: dict[str, int] = {"passed": 0}
    for group in summary.split(", "):
        count, word = group.split(" ", 1)
        if word in {"errors", "warnings"}:
            word = word[:-1]
        tally[word] = tally.get(word, 0) + int(count)
    return tally


def evaluate_behavioral_gate(
    authority: Mapping[str, Any],
    validation_receipts: Iterable[Mapping[str, Any]],
) -> dict[str, Any]:
    """Evaluate task-type behavior from observed validation receipts.

    Generic work remains backward compatible. Specialized work fails closed
    on missing, failed, duplicated, or malformed role evidence. Performance
    work additionally requires two numeric, same-metric receipts and computes
    the direction/threshold verdict itself.
    """

    commands = list(authority.get("validation") or [])
    sandbox_rows = bool(commands)
    try:
        # NF-2026-03072: on a host-commands-only card the roles describe the
        # joined host argv (behavioral_contract_rows); a host-only performance
        # card is refused there by name.
        commands = behavioral_contract_rows(authority)
        declared = authority.get("validation_roles")
        if (
            not sandbox_rows
            and _work_kind_token(authority.get("work_kind")) == WORK_KIND_GENERIC
            and all(
                str(role or "").strip().lower() == VALIDATION_ROLE_GENERIC
                for role in (declared or [])
            )
        ):
            # Generic work without sandbox rows keeps today's empty gate whether
            # or not this authority carries host_commands (a Windows Dart card
            # stores one generic role per host row).
            commands, declared = [], None
        # Finalize keeps its own performance_metric_role_duplicate check below,
        # so the create-time performance role rule is not applied here.
        kind, declared_roles = normalize_behavioral_contract(
            authority.get("work_kind"),
            commands,
            declared,
            enforce_performance_roles=False,
        )
    except ValueError as exc:
        return {
            "schema_id": BEHAVIORAL_GATE_SCHEMA_ID,
            "applicable": True,
            "passed": False,
            "work_kind": str(authority.get("work_kind") or WORK_KIND_GENERIC),
            "reason": str(exc),
            "required_roles": [],
            "observed_roles": [],
            "checks": [],
        }
    receipts = [dict(row) for row in validation_receipts]
    # NF-2026-03072: a host-commands-only card has zero sandbox receipts; each
    # role row waits for the host stage's row of the same position
    # (pending_host_measurement, never passed by the deferral). Generic work
    # keeps today's empty, not-applicable gate.
    host_only = not sandbox_rows and bool(commands) and not receipts
    if host_only and kind == WORK_KIND_GENERIC:
        commands, declared_roles, host_only = [], [], False
    if not host_only and len(receipts) != len(commands):
        applicable = kind != WORK_KIND_GENERIC
        return {
            "schema_id": BEHAVIORAL_GATE_SCHEMA_ID,
            "applicable": applicable,
            "passed": False if applicable else None,
            "work_kind": kind,
            "reason": "behavioral_validation_receipt_count_mismatch",
            "required_roles": list(_REQUIRED_BEHAVIORAL_ROLES.get(kind, ())),
            "observed_roles": [],
            "checks": [],
        }

    checks: list[dict[str, Any]] = []
    by_role: dict[str, list[dict[str, Any]]] = {}
    for index, (command, role, receipt) in enumerate(
        zip(
            commands,
            declared_roles,
            [{} for _ in commands] if host_only else receipts,
            strict=True,
        )
    ):
        role_parts = validation_role_parts(role)
        if host_only:
            checks.append(
                {
                    "index": index,
                    "role": role,
                    "command": str(command),
                    "passed": False,
                    "returncode": None,
                    "timed_out": False,
                    BEHAVIORAL_PENDING_HOST_MEASUREMENT: {
                        "host_stage_command": str(command),
                        "host_only": True,
                    },
                }
            )
            for part in role_parts:
                by_role.setdefault(part, []).append(receipt)
            continue
        try:
            observed_parts: tuple[str, ...] | None = validation_role_parts(
                receipt.get("behavioral_role") or role
            )
        except ValueError:
            observed_parts = None
        command_matches = str(receipt.get("declared_command") or receipt.get("command") or "") == str(command)
        passed = (
            observed_parts == role_parts
            and command_matches
            and _validation_receipt_passed(receipt)
        )
        check = {
            "index": index,
            "role": role,
            "command": str(command),
            "passed": passed,
            "returncode": receipt.get("returncode"),
            "timed_out": bool(receipt.get("timed_out")),
        }
        if passed and role != VALIDATION_ROLE_GENERIC:
            tally = _pytest_tally(receipt)
            if tally is not None and tally["passed"] + tally.get("xpassed", 0) == 0:
                check["passed"] = False
                check["pytest_tally"] = tally
                # NF-2026-02620: a 0-passed row fully explained by env-skips
                # already routed to the host stage waits for its measurement.
                from . import validation_skip_audit  # NF-2026-02638: lazy import

                if kind != WORK_KIND_PERFORMANCE and validation_skip_audit.routed_env_skip_explains(
                    receipt, tally
                ):
                    check[BEHAVIORAL_PENDING_HOST_MEASUREMENT] = {
                        "host_stage_command": str(
                            receipt.get(validation_skip_audit.HOST_STAGE_COMMAND)
                        ),
                    }
                else:
                    check["unmeasured"] = "no_tests_passed"
        checks.append(check)
        for part in role_parts:
            by_role.setdefault(part, []).append(receipt)

    applicable = kind != WORK_KIND_GENERIC
    required = list(_REQUIRED_BEHAVIORAL_ROLES.get(kind, ()))
    if not applicable:
        return {
            "schema_id": BEHAVIORAL_GATE_SCHEMA_ID,
            "applicable": False,
            "passed": None,
            "work_kind": kind,
            "reason": "generic_work_kind",
            "required_roles": [],
            "observed_roles": sorted(by_role),
            "checks": checks,
        }
    missing = [role for role in required if role not in by_role]
    failed = [
        check["role"]
        for check in checks
        if not check["passed"]
        and "unmeasured" not in check
        and BEHAVIORAL_PENDING_HOST_MEASUREMENT not in check
    ]
    unmeasured = [check["role"] for check in checks if "unmeasured" in check]
    if missing or failed or unmeasured:
        if missing:
            reason = "behavioral_evidence_missing:" + ",".join(missing)
        elif failed:
            reason = "behavioral_evidence_failed:" + ",".join(sorted(set(failed)))
        else:
            reason = "behavioral_evidence_unmeasured:" + ",".join(
                sorted(set(unmeasured))
            )
        return {
            "schema_id": BEHAVIORAL_GATE_SCHEMA_ID,
            "applicable": True,
            "passed": False,
            "work_kind": kind,
            "reason": reason,
            "required_roles": required,
            "observed_roles": sorted(by_role),
            "checks": checks,
        }
    pending = sorted(
        {check["role"] for check in checks if BEHAVIORAL_PENDING_HOST_MEASUREMENT in check}
    )
    if pending:
        # NF-2026-02620: never passed by the deferral alone; the host stage's
        # measurement decides (fold_host_behavioral_measurement).
        return {
            "schema_id": BEHAVIORAL_GATE_SCHEMA_ID,
            "applicable": True,
            "passed": False,
            "work_kind": kind,
            "reason": BEHAVIORAL_PENDING_REASON_PREFIX + ",".join(pending),
            BEHAVIORAL_PENDING_HOST_MEASUREMENT: pending,
            "required_roles": required,
            "observed_roles": sorted(by_role),
            "checks": checks,
        }

    measurements: dict[str, Any] | None = None
    if kind == WORK_KIND_PERFORMANCE:
        # One combined "baseline+delta" command would measure itself against
        # itself; the baseline and the delta must be two distinct receipts.
        if (
            len(by_role[VALIDATION_ROLE_BASELINE]) != 1
            or len(by_role[VALIDATION_ROLE_DELTA]) != 1
            or by_role[VALIDATION_ROLE_BASELINE][0] is by_role[VALIDATION_ROLE_DELTA][0]
        ):
            return {
                "schema_id": BEHAVIORAL_GATE_SCHEMA_ID,
                "applicable": True,
                "passed": False,
                "work_kind": kind,
                "reason": "performance_metric_role_duplicate",
                "required_roles": required,
                "observed_roles": sorted(by_role),
                "checks": checks,
            }
        try:
            baseline = _performance_metric(
                by_role[VALIDATION_ROLE_BASELINE][0], VALIDATION_ROLE_BASELINE
            )
            candidate = _performance_metric(
                by_role[VALIDATION_ROLE_DELTA][0], VALIDATION_ROLE_DELTA
            )
            for identity_field in ("metric", "unit"):
                if baseline[identity_field] != candidate[identity_field]:
                    raise _performance_metric_refusal(
                        "performance_metric_identity_mismatch",
                        VALIDATION_ROLE_DELTA,
                        field=identity_field,
                    )
            direction = str(candidate.get("direction") or "").strip().lower()
            if direction not in {"lower", "higher"}:
                raise _performance_metric_refusal(
                    "performance_metric_direction_invalid",
                    VALIDATION_ROLE_DELTA,
                    field="direction",
                )
            tolerance = candidate.get("max_regression_percent", 0)
            if isinstance(tolerance, bool) or not isinstance(tolerance, (int, float)):
                raise _performance_metric_refusal(
                    "performance_metric_tolerance_invalid",
                    VALIDATION_ROLE_DELTA,
                    field="max_regression_percent",
                )
            tolerance = float(tolerance)
            if not math.isfinite(tolerance) or not 0 <= tolerance <= 100:
                raise _performance_metric_refusal(
                    "performance_metric_tolerance_invalid",
                    VALIDATION_ROLE_DELTA,
                    field="max_regression_percent",
                )
            baseline_value = float(baseline["value"])
            candidate_value = float(candidate["value"])
            threshold = (
                baseline_value * (1 + tolerance / 100)
                if direction == "lower"
                else baseline_value * (1 - tolerance / 100)
            )
            metric_passed = (
                candidate_value <= threshold
                if direction == "lower"
                else candidate_value >= threshold
            )
            measurements = {
                "metric": baseline["metric"],
                "unit": baseline["unit"],
                "baseline": baseline_value,
                "candidate": candidate_value,
                "direction": direction,
                "max_regression_percent": tolerance,
                "threshold": threshold,
            }
            if not metric_passed:
                raise ValueError("performance_regression_exceeds_threshold")
        except ValueError as exc:
            return {
                "schema_id": BEHAVIORAL_GATE_SCHEMA_ID,
                "applicable": True,
                "passed": False,
                "work_kind": kind,
                "reason": str(exc),
                "required_roles": required,
                "observed_roles": sorted(by_role),
                "checks": checks,
                "measurements": measurements,
            }

    result = {
        "schema_id": BEHAVIORAL_GATE_SCHEMA_ID,
        "applicable": True,
        "passed": True,
        "work_kind": kind,
        "reason": "",
        "required_roles": required,
        "observed_roles": sorted(by_role),
        "checks": checks,
    }
    if measurements is not None:
        result["measurements"] = measurements
    return result


def behavioral_gate_awaits_host(gate: object) -> bool:
    """True for a gate whose only open roles wait for the host stage (NF-2026-02620).

    Such a gate is still ``passed: False``; review_ready records it instead of
    failing, and accept stays refused until
    :func:`fold_host_behavioral_measurement` satisfies every pending role.
    """
    if not isinstance(gate, Mapping):
        return False
    pending = gate.get(BEHAVIORAL_PENDING_HOST_MEASUREMENT)
    return (
        gate.get("applicable") is True
        and gate.get("passed") is False
        and str(gate.get("reason") or "").startswith(BEHAVIORAL_PENDING_REASON_PREFIX)
        and isinstance(pending, list)
        and bool(pending)
    )


def _host_measurement(check: Mapping[str, Any], row: object) -> dict[str, Any]:
    """The host stage's verdict on one pending role check; a missing/unread row fails.

    NF-2026-03072: a host-commands-only check (``host_only``) whose command is
    not pytest (flutter/dart/cmake/ctest/npm) keeps returncode semantics, the
    rule the sandbox gate applies when :func:`_pytest_tally` is None; a pytest
    command still needs a summary with a passed test. Env-skip routed checks
    always need the summary.
    """
    if not isinstance(row, Mapping):
        return {"satisfied": False, "reason": "host_row_missing"}
    returncode = row.get("returncode")
    if row.get("timed_out") or row.get("stalled") or returncode != 0:
        return {"satisfied": False, "reason": "host_red", "returncode": returncode}
    command = str(check.get("command") or "")
    tally = _pytest_tally({"command": command, "stdout_tail": row.get("stdout_tail")})
    if tally is None:
        pending = check.get(BEHAVIORAL_PENDING_HOST_MEASUREMENT)
        host_only = isinstance(pending, Mapping) and pending.get("host_only") is True
        if host_only and not _is_pytest_command(command):
            return {"satisfied": True, "reason": "", "returncode": returncode}
        return {"satisfied": False, "reason": "host_no_summary", "returncode": returncode}
    measured = {"returncode": returncode, "pytest_tally": tally}
    if tally["passed"] + tally.get("xpassed", 0) == 0:
        return {"satisfied": False, "reason": "host_no_tests_passed", **measured}
    return {"satisfied": True, "reason": "", **measured}


def fold_host_behavioral_measurement(
    gate: Mapping[str, Any], host_rows: Mapping[int, Mapping[str, Any]]
) -> dict[str, Any]:
    """*gate* after the host stage measured its pending roles (NF-2026-02620).

    *host_rows* maps a pending check's ``index`` to the host-stage row that ran
    its ``host_stage_command`` on the combined tree. A green row with at least
    one passed test satisfies the role; a red, missing or summary-less row, or
    one that again passed nothing, fails it with that measured reason. The
    deferral alone never passes: the gate passes only when every pending role
    was measured green. A gate that awaits nothing is returned unchanged.
    """
    if not behavioral_gate_awaits_host(gate):
        return dict(gate) if isinstance(gate, Mapping) else {}
    checks = [dict(check) for check in gate.get("checks") or [] if isinstance(check, Mapping)]
    failures: list[str] = []
    measured_roles: list[str] = []
    for check in checks:
        if BEHAVIORAL_PENDING_HOST_MEASUREMENT not in check:
            continue
        index = check.get("index")
        row = host_rows.get(index) if isinstance(index, int) else None
        verdict = _host_measurement(check, row)
        check["host_measurement"] = verdict
        role = str(check.get("role") or "")
        if verdict["satisfied"]:
            check["passed"] = True
            measured_roles.append(role)
        else:
            failures.append(f"{role}:{verdict['reason']}")
    if not measured_roles and not failures:
        failures.append("pending_checks_missing")  # a pending list with no pending check
    folded = {**gate, "checks": checks}
    if failures:
        folded["passed"] = False
        folded["reason"] = BEHAVIORAL_HOST_FAILED_REASON_PREFIX + ",".join(sorted(failures))
        return folded
    folded["passed"] = all(bool(check.get("passed")) for check in checks)
    folded["reason"] = "" if folded["passed"] else "behavioral_evidence_failed:host_fold"
    folded[BEHAVIORAL_PENDING_HOST_MEASUREMENT] = []
    folded["host_measured_roles"] = sorted(set(measured_roles))
    return folded


# NF-2026-03062: the production-path markers that floor ``concurrency`` by
# default, and the primitives a measured diff must touch to keep it. Matching
# is case-insensitive with letters and digits as the only word characters, so
# ``self._lock`` and ``with lock:`` match while ``block``/``clock`` do not.
# Over-matching only keeps the signal; it can never clear it.
CONCURRENCY_PATH_MARKERS = (
    "thread", "concurr", "callback", "queue", "process_launcher", "worker_workspace",
)
CONCURRENCY_EVIDENCE_SCHEMA_ID = "aiworkhub.concurrency_signal_evidence.v1"
CONCURRENCY_DIFF_CONTEXT_LINES = 10
CONCURRENCY_EVIDENCE_MAX_BYTES = 4 * 1024 * 1024
# difflib is quadratic at worst; a longer file keeps the marker unmeasured.
CONCURRENCY_EVIDENCE_MAX_LINES = 20_000
_CONCURRENCY_PRIMITIVE_PATTERNS = (
    re.compile(
        r"(?<![a-z0-9])(?:threading|j?threads?|memory_order\w*|(?:un|dead|f|r|rw)?lock(?:s|ed|ing)?"
        r"|semaphores?|queues?|asyncio|async|await|multiprocessing|\w*executor"
        r"|popen|subprocess|mutex(?:es)?|atomic\w*|volatile|condition_variable"
        r"|goroutines?|chan|go\s+func|synchronized|interlocked|isolates?|waitgroup"
        r"|concurrent\w*|busy_timeout|o_excl|begin\s+immediate)(?![a-z0-9])",
        re.IGNORECASE,
    ),
    re.compile(
        r"(?<![a-z0-9])(?:signal\.|kill\(|os\.replace\b|msvcrt\.locking|fcntl|arc<|monitor\.)",
        re.IGNORECASE,
    ),
    # Capitalised only: a lower-case "condition" or "event(" is ordinary prose.
    re.compile(r"(?<![A-Za-z0-9])(?:Condition|Event\()"),
    # CamelCase parts: FileLock, ThreadPool, PriorityQueue, AsyncClient, lockFile.
    re.compile(
        r"(?:Lock|Thread|Queue|Semaphore|Mutex|Atomic)(?:s|ed|ing)?(?![a-z])"
        r"|(?:Async|Concurrent)(?![a-z])"
        r"|(?<![A-Za-z0-9])(?:lock|thread|queue|semaphore|mutex|atomic|async)"
        r"(?:s|ed|ing)?(?=[A-Z0-9])"
    ),
)


class ConcurrencyEvidenceError(ValueError):
    """A named reason one path's change cannot be measured (keeps the marker)."""


def concurrency_diff_touches_primitive(
    before: str, after: str, *, context_lines: int = CONCURRENCY_DIFF_CONTEXT_LINES
) -> bool:
    """Whether changing ``before`` into ``after`` touches a concurrency primitive.

    Pure (NF-2026-03062). Every hunk counts whole: its removed lines, its added
    lines and at least ``CONCURRENCY_DIFF_CONTEXT_LINES`` unchanged lines on each
    side, so an edit inside a ``with lock:`` block keeps the signal. Identical
    texts have no hunk and touch nothing.
    """
    import difflib

    old, new = before.splitlines(), after.splitlines()
    context = max(CONCURRENCY_DIFF_CONTEXT_LINES, int(context_lines))
    for group in difflib.SequenceMatcher(None, old, new).get_grouped_opcodes(context):
        for _tag, i1, i2, j1, j2 in group:
            for line in (*old[i1:i2], *new[j1:j2]):
                if any(pattern.search(line) for pattern in _CONCURRENCY_PRIMITIVE_PATTERNS):
                    return True
    return False


def _concurrency_side_text(root: Path, relative: str) -> str:
    path = root / relative
    if path.is_symlink() or not path.is_file():
        raise ConcurrencyEvidenceError("path_absent_or_link")
    if not path.resolve().is_relative_to(root.resolve()):
        raise ConcurrencyEvidenceError("path_outside_root")
    with path.open("rb") as handle:
        data = handle.read(CONCURRENCY_EVIDENCE_MAX_BYTES + 1)
    if len(data) > CONCURRENCY_EVIDENCE_MAX_BYTES:
        raise ConcurrencyEvidenceError(f"diff_truncated:max_bytes={CONCURRENCY_EVIDENCE_MAX_BYTES}")
    if b"\0" in data:
        raise ConcurrencyEvidenceError("binary")
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ConcurrencyEvidenceError("unreadable_encoding") from exc
    if len(text.splitlines()) > CONCURRENCY_EVIDENCE_MAX_LINES:
        raise ConcurrencyEvidenceError(f"diff_truncated:max_lines={CONCURRENCY_EVIDENCE_MAX_LINES}")
    return text


def measure_concurrency_evidence(
    baseline_root: Path | str, candidate_root: Path | str, *, changed_paths: Iterable[str]
) -> dict[str, Any]:
    """Measure, per concurrency-marked changed path, whether its diff touches a primitive.

    Coordinator-side only: ``run_review_ready_quality_gate`` passes the
    canonical tree and the candidate tree; worker prose never reaches it. Each
    record is bound to the candidate bytes by accept's own hash rule and fails
    closed with a named ``error`` (``touches_primitive`` stays ``None``) when a
    side is absent or a link (deleted, added, renamed), binary, not UTF-8, over
    the byte cap, past ``MAX_AFFECTED_PATHS``, or the helper raised.
    """
    from types import SimpleNamespace

    from .process_launcher_acceptance import changed_path_hashes

    baseline, candidate = Path(baseline_root), Path(candidate_root)
    marked = sorted({
        normalized
        for normalized in (str(path).replace("\\", "/") for path in changed_paths)
        if any(marker in normalized.lower() for marker in CONCURRENCY_PATH_MARKERS)
    })
    hashes = changed_path_hashes(SimpleNamespace(path=candidate), marked)  # type: ignore[arg-type]
    records: dict[str, dict[str, Any]] = {}
    for index, relative in enumerate(marked):
        record: dict[str, Any] = {
            "sha256": hashes.get(relative),
            "touches_primitive": None,
            "error": "",
        }
        try:
            if index >= MAX_AFFECTED_PATHS:
                raise ConcurrencyEvidenceError(f"path_cap_exceeded:max={MAX_AFFECTED_PATHS}")
            record["touches_primitive"] = concurrency_diff_touches_primitive(
                _concurrency_side_text(baseline, relative),
                _concurrency_side_text(candidate, relative),
            )
        except ConcurrencyEvidenceError as exc:
            record["error"] = str(exc)
        except Exception as exc:  # noqa: BLE001 -- any helper error keeps the marker
            record["error"] = f"helper_error:{type(exc).__name__}"[:300]
        records[relative] = record
    return {
        "schema_id": CONCURRENCY_EVIDENCE_SCHEMA_ID,
        "context_lines": CONCURRENCY_DIFF_CONTEXT_LINES,
        "paths": records,
    }


def concurrency_evidence_clears(evidence: Any, concurrency_paths: Iterable[str]) -> bool:
    """True only when measured evidence shows no marked path touches a primitive.

    Total and fail closed: absent, foreign or malformed evidence, a path with
    no record, a record with an error, an unmeasured verdict or no bound
    sha256 all answer False, which keeps the path marker.
    """
    if not isinstance(evidence, Mapping):
        return False
    if evidence.get("schema_id") != CONCURRENCY_EVIDENCE_SCHEMA_ID:
        return False
    records = evidence.get("paths")
    wanted = [str(path).replace("\\", "/").lower() for path in concurrency_paths]
    if not isinstance(records, Mapping) or not wanted:
        return False
    by_path = {str(key).replace("\\", "/").lower(): value for key, value in records.items()}
    if len(by_path) != len(records):
        return False  # two records collide on case: never guess which one counts
    for path in wanted:
        record = by_path.get(path)
        if not (
            isinstance(record, Mapping)
            and record.get("touches_primitive") is False
            and not record.get("error")
            and isinstance(record.get("sha256"), str)
            and len(record["sha256"]) == 64
        ):
            return False
    return True


def concurrency_evidence_bound_to(
    evidence: Any, decided_path_hashes: Any
) -> dict[str, Any] | None:
    """``evidence`` when every recorded sha256 equals the bytes being decided, else None.

    ``decided_path_hashes`` is ``{path: sha256}`` under accept's hash rule for
    the candidate the caller is deciding; a missing, ``None`` or different hash
    for any recorded path (manager-corrected or re-finalized bytes) drops the
    whole evidence, so the path marker applies again.
    """
    if not isinstance(evidence, Mapping) or not isinstance(decided_path_hashes, Mapping):
        return None
    if evidence.get("schema_id") != CONCURRENCY_EVIDENCE_SCHEMA_ID:
        return None
    records = evidence.get("paths")
    if not isinstance(records, Mapping) or not records:
        return None
    for path, record in records.items():
        expected = record.get("sha256") if isinstance(record, Mapping) else None
        if not isinstance(expected, str) or not expected:
            return None
        if decided_path_hashes.get(path) != expected:
            return None
    return dict(evidence)


def derive_risk_signals(
    card: Mapping[str, Any],
    changed_paths: Iterable[str],
    *,
    destructive_checks: Iterable[EvidenceCheck | Mapping[str, Any]] = (),
    concurrency_evidence: Mapping[str, Any] | None = None,
) -> list[str]:
    """Derive monotonic quality floors from the exact card and candidate diff.

    Manager-supplied signals may add stricter floors later, but cannot erase
    these observed signals. Detection is deliberately deterministic and
    path/card based; worker prose is never an authority source. The one
    content-aware exception (NF-2026-03062): ``concurrency_evidence`` from
    :func:`measure_concurrency_evidence`, already bound to the decided bytes,
    may clear the ``concurrency`` path marker and nothing else.
    """

    paths = tuple(sorted(dict.fromkeys(str(value) for value in changed_paths)))
    lowered = tuple(path.replace("\\", "/").lower() for path in paths)
    signals: set[str] = set()
    task_type = str(card.get("task_type") or "").strip().lower()
    if not task_type:
        project_context = card.get("project_context")
        if isinstance(project_context, Mapping):
            task_type = str(project_context.get("task_type") or "").strip().lower()
    read_only = card.get("read_only") is True
    code_change = (task_type == "code" and not read_only) or any(
        Path(path).suffix.lower() in _SOURCE_CODE_SUFFIXES for path in paths
    )
    if code_change:
        signals.add("code_change")
    if code_change and task_type == "code" and not (card.get("validation") or []):
        signals.add("missing_validation")
    if len(paths) > 1:
        signals.add("combined_change")

    def is_test_path(path: str) -> bool:
        base = path.rsplit("/", 1)[-1]
        return (
            path.split("/", 1)[0] == "tests"
            or (base.startswith("test_") and base.endswith(".py"))
            or base.endswith("_test.py")
        )

    production = tuple(path for path in lowered if not is_test_path(path))

    def path_has(*markers: str) -> bool:
        return any(any(marker in path for marker in markers) for path in production)

    if path_has("/__init__.py", "/api/", "server.py", "runtime_adapters.py", "public/"):
        signals.add("public_api")
    # What a worker may read or call is a sandbox boundary, whatever the file is named.
    confinement = ("landlock", "appcontainer", "seccomp", "read_roots")
    if path_has(
        "authority", "permission", "policy", "sandbox", "credential", "identity", *confinement
    ) or any(
        # NF-2026-02257: "route" as a whole path token (manager_route.py), never a
        # substring, so a UI router.dart or lib/routes/ link stays out of high tier.
        token in {"route", "routing"}
        for path in production
        for token in re.split(r"[^a-z0-9]+", path)
    ):
        signals.add("authority_boundary")
    concurrency_paths = [
        path for path in production if any(marker in path for marker in CONCURRENCY_PATH_MARKERS)
    ]
    # NF-2026-03062: the path marker stays the default; only coordinator-measured
    # evidence that no hunk of ANY marked path touches a primitive clears it.
    if concurrency_paths and not concurrency_evidence_clears(
        concurrency_evidence, concurrency_paths
    ):
        signals.add("concurrency")
    if path_has("migration", "schema", "sqlite", "database", "task_store.py", "storage.py"):
        signals.add("schema_migration")
    def is_token_usage_meter(path: str) -> bool:
        # NF-2026-00601: only the BASENAME stem decides the meter exemption, so
        # accounting/api_token.py or telemetry/refresh_token.py stay flagged.
        stem = path.rsplit("/", 1)[-1].split(".", 1)[0]
        words = [word for word in re.split(r"[^a-z0-9]+", stem) if word]
        return any(word.startswith("token") for word in words) and bool(
            _TOKEN_USAGE_METER_WORDS.intersection(words)
        )

    if path_has(
        "security", "crypto", "secret", "credential", "auth", "sandbox", "permission", *confinement
    ) or any(
        # NF-2026-00601: plain substring "token" (fails closed on fused names such
        # as apitoken.py / accesstoken.ts / csrftoken.py); the only exemption is
        # a basename that names a model-token usage meter (token_usage.py).
        "token" in path and not is_token_usage_meter(path)
        for path in production
    ):
        signals.add("security_sensitive")
    # NF-2026-01151: the release signal marks shipped release artifacts only. A
    # bare "/release" substring made scripts/release_cut.py critical (Opus at max
    # effort); the exact artifacts are manifests, workflows and a CHANGELOG.md basename.
    if path_has("pyproject.toml", "package.json", ".github/workflows/") or any(
        path.rsplit("/", 1)[-1] == "changelog.md" for path in production
    ):
        signals.add("release")
    # NF-2026-02474: the built-in protected list only -- pure, no IO -- so the
    # review_ready observation names the same high floor accept_review will.
    # accept_review adds the canonical repository's own list on top.
    from . import protected_paths_gate  # NF-2026-02638: lazy, off the MCP startup path

    if protected_paths_gate.protected_changed_paths(
        paths, protected_paths_gate.DEFAULT_PROTECTED_PATTERNS
    ):
        signals.add(PROTECTED_PATH_SIGNAL)

    for check in destructive_checks:
        payload = check.to_dict() if isinstance(check, EvidenceCheck) else dict(check)
        if payload.get("status") == STATUS_FAILED:
            signals.add("destructive_change")
            break
    return sorted(signals)


# ---------------------------------------------------------------------------
# Read-efficiency gate (audit 2026-09-07 s5.3).
#
# ``read_efficiency.analyze_read_efficiency`` and the provider parser in
# ``process_launcher_read_efficiency`` have measured worker read discipline
# since 0.10.x, but nothing consumed the record: it reached one dashboard tile
# and stopped. This section turns that record into a reported gate signal.
#
# The gate is deliberately non-blocking by default. The record is produced per
# finished worker process and, until it is persisted, the aggregate window is
# only the live process report -- far too small a denominator to justify
# refusing a candidate. ``blocking`` is a separate, explicitly-off switch; the
# default path can only ever report.
#
# An unobserved or under-sampled run reports rates of ``None`` and status
# not_available. It never reports 0.0, because "no evidence" and "measured
# zero" are different facts and a gate that conflates them is worse than no
# gate at all.
# ---------------------------------------------------------------------------

READ_EFFICIENCY_GATE_SCHEMA_ID = "aiworkhub.read_efficiency_gate.v1"

# Sample: 250 provider stdout logs under
# .aiworkhub/runtime/process_logs/processes (2026-09-07), of which 131 carried
# read evidence and 105 carried at least READ_EFFICIENCY_MIN_MEASURED_READS
# reads. Measured percentiles over those 105 runs:
#   unbounded_read_rate      p50 22.2  p75 40.0  p90 66.7
#   unknown_repetition_rate  p50 60.0  p75 75.0  p90 80.0
# Thresholds are set near p90 rather than p75 so the signal marks the clearly
# worst runs instead of a whole quartile: at these values the unbounded signal
# fires on 14/105 runs (13.3%) and the repetition signal on 13/105 (12.4%).
READ_EFFICIENCY_UNBOUNDED_READ_RATE_THRESHOLD = 60.0
READ_EFFICIENCY_UNKNOWN_REPETITION_RATE_THRESHOLD = 80.0

# Below this many observed reads a percentage is sampling noise, not
# discipline: one unbounded read in a two-read run is already 50%. Chosen from
# the same sample -- p50/p75 of both rates are unstable under 5 reads and
# stable from 5 upward.
READ_EFFICIENCY_MIN_MEASURED_READS = 5

# The blocking switch. Off means the gate can only ever report.
READ_EFFICIENCY_BLOCKING_DEFAULT = False

READ_EFFICIENCY_MEASUREMENT_LABEL = (
    "observed_provider_read_events_only_no_token_or_cost_claim"
)
READ_EFFICIENCY_STATE_MEASURED = "measured"
READ_EFFICIENCY_STATE_UNOBSERVED = "unobserved"
READ_EFFICIENCY_STATE_BELOW_MINIMUM_SAMPLE = "below_minimum_sample"
READ_EFFICIENCY_SIGNAL_UNBOUNDED = "unbounded_read_rate_above_threshold"
READ_EFFICIENCY_SIGNAL_UNKNOWN_REPETITION = (
    "unknown_repetition_rate_above_threshold"
)


def _read_efficiency_rate(numerator: Any, denominator: int) -> float | None:
    """Return a percentage, or ``None`` when the numerator is not a count."""

    if denominator <= 0:
        return None
    if isinstance(numerator, bool) or not isinstance(numerator, int):
        return None
    if numerator < 0:
        return None
    return round(100.0 * numerator / denominator, 1)


def evaluate_read_efficiency_gate(
    read_efficiency: Mapping[str, Any] | None,
    *,
    blocking: bool = READ_EFFICIENCY_BLOCKING_DEFAULT,
    unbounded_read_rate_threshold: float = (
        READ_EFFICIENCY_UNBOUNDED_READ_RATE_THRESHOLD
    ),
    unknown_repetition_rate_threshold: float = (
        READ_EFFICIENCY_UNKNOWN_REPETITION_RATE_THRESHOLD
    ),
    minimum_measured_reads: int = READ_EFFICIENCY_MIN_MEASURED_READS,
) -> dict[str, Any]:
    """Report worker read discipline as one honest gate signal.

    ``read_efficiency`` is a ``aiworkhub.provider_read_efficiency.v2`` record
    as stored in the process report. Absent, malformed or under-sampled
    evidence yields ``measured=False``, ``None`` rates and status
    not_available -- never a measured zero, and never a block.
    """

    record: Mapping[str, Any] = (
        read_efficiency if isinstance(read_efficiency, Mapping) else {}
    )
    raw_total = record.get("total_reads")
    total_reads = (
        raw_total
        if isinstance(raw_total, int) and not isinstance(raw_total, bool)
        else 0
    )
    total_reads = max(0, total_reads)
    evidence_observed = bool(record.get("evidence_observed"))

    if not record or not evidence_observed or total_reads <= 0:
        state = READ_EFFICIENCY_STATE_UNOBSERVED
    elif total_reads < max(1, int(minimum_measured_reads)):
        state = READ_EFFICIENCY_STATE_BELOW_MINIMUM_SAMPLE
    else:
        state = READ_EFFICIENCY_STATE_MEASURED

    measured = state == READ_EFFICIENCY_STATE_MEASURED
    unbounded_rate = (
        _read_efficiency_rate(record.get("unbounded_reads"), total_reads)
        if measured
        else None
    )
    unknown_rate = (
        _read_efficiency_rate(record.get("unknown_repetitions"), total_reads)
        if measured
        else None
    )

    signals: list[str] = []
    if unbounded_rate is not None and unbounded_rate >= unbounded_read_rate_threshold:
        signals.append(READ_EFFICIENCY_SIGNAL_UNBOUNDED)
    if (
        unknown_rate is not None
        and unknown_rate >= unknown_repetition_rate_threshold
    ):
        signals.append(READ_EFFICIENCY_SIGNAL_UNKNOWN_REPETITION)

    blocking_enabled = bool(blocking)
    # A signal blocks only when the switch is on. With the switch off the gate
    # is an observation and the fold must not see a failure.
    blocked = bool(signals) and blocking_enabled
    if not measured:
        status = STATUS_NOT_AVAILABLE
        verdict = "unmeasured"
    elif signals:
        status = STATUS_FAILED if blocked else STATUS_PASSED
        verdict = "above_threshold"
    else:
        status = STATUS_PASSED
        verdict = "within_threshold"

    if not measured:
        summary = (
            "read efficiency unmeasured "
            f"({state}; observed reads={total_reads}, "
            f"minimum={max(1, int(minimum_measured_reads))})"
        )
    else:
        summary = (
            f"read efficiency over {total_reads} observed reads: "
            f"unbounded {unbounded_rate}% "
            f"(threshold {unbounded_read_rate_threshold}%), "
            f"unknown repetition {unknown_rate}% "
            f"(threshold {unknown_repetition_rate_threshold}%)"
        )

    return {
        "schema_id": READ_EFFICIENCY_GATE_SCHEMA_ID,
        "measured": measured,
        "measurement_state": state,
        "measurement_label": READ_EFFICIENCY_MEASUREMENT_LABEL,
        "evidence_observed": evidence_observed,
        # The honest denominator travels with every rate.
        "observed_reads": total_reads,
        "minimum_measured_reads": max(1, int(minimum_measured_reads)),
        "unbounded_read_rate": unbounded_rate,
        "unknown_repetition_rate": unknown_rate,
        "unbounded_read_rate_threshold": float(unbounded_read_rate_threshold),
        "unknown_repetition_rate_threshold": float(unknown_repetition_rate_threshold),
        "signals": signals,
        "verdict": verdict,
        "status": status,
        "blocking_enabled": blocking_enabled,
        "blocked": blocked,
        "disposition": (
            FINDING_DISPOSITION_DEFECT
            if blocked
            else FINDING_DISPOSITION_OBSERVATION
        ),
        "summary": summary,
    }


def read_efficiency_evidence_check(
    read_efficiency: Mapping[str, Any] | None,
    *,
    blocking: bool = READ_EFFICIENCY_BLOCKING_DEFAULT,
    **thresholds: Any,
) -> EvidenceCheck:
    """Return the read-efficiency gate as one canonical evidence-schema row."""

    gate = evaluate_read_efficiency_gate(
        read_efficiency, blocking=blocking, **thresholds
    )
    return EvidenceCheck(
        check_id="read_efficiency",
        kind="observability",
        status=str(gate["status"]),
        summary=str(gate["summary"]),
        provenance=READ_EFFICIENCY_MEASUREMENT_LABEL,
    )


_RISK_PROFILES: dict[str, dict[str, Any]] = {
    RISK_LOW: {
        "required_reviewer_lenses": (),
        "combined_tree_required": False,
        "cross_provider_required": False,
        "explicit_human_approval_required": False,
    },
    RISK_MEDIUM: {
        "required_reviewer_lenses": (LENS_CORRECTNESS,),
        "combined_tree_required": True,
        "cross_provider_required": False,
        "explicit_human_approval_required": False,
    },
    RISK_HIGH: {
        # Measured 2026-09-01: only correctness/security findings force
        # refinement (see the refine_required fold below); a code_quality
        # report almost never changes the outcome yet costs a full reviewer
        # run (~150-450k input tokens) on the workhorse tier. code_quality
        # stays required at critical only.
        "required_reviewer_lenses": (
            LENS_CORRECTNESS,
            LENS_SECURITY,
        ),
        "combined_tree_required": True,
        "cross_provider_required": True,
        "explicit_human_approval_required": True,
    },
    RISK_CRITICAL: {
        "required_reviewer_lenses": (
            LENS_CORRECTNESS,
            LENS_SECURITY,
            LENS_CODE_QUALITY,
        ),
        "combined_tree_required": True,
        "cross_provider_required": True,
        "explicit_human_approval_required": True,
    },
}

_CHECK_KIND_LENSES: dict[str, tuple[str, ...]] = {
    "build": (LENS_DOES_IT_RUN,),
    "test": (LENS_CORRECTNESS, LENS_DOES_IT_RUN, LENS_TEST_ADEQUACY),
    "lint": (LENS_CODE_QUALITY,),
    "typecheck": (LENS_CODE_QUALITY, LENS_CORRECTNESS),
    "static_analysis": (LENS_CODE_QUALITY,),
    "security": (LENS_SECURITY,),
    "dependency": (LENS_SECURITY,),
    "secret_scan": (LENS_SECURITY,),
    "coverage": (LENS_TEST_ADEQUACY,),
    "benchmark": (LENS_DOES_IT_RUN,),
    "memory_safety": (LENS_SECURITY, LENS_CORRECTNESS),
    "robustness": (LENS_CORRECTNESS, LENS_TEST_ADEQUACY),
    "requirements": (LENS_REQUIREMENTS_SCOPE,),
    "scope": (LENS_REQUIREMENTS_SCOPE,),
}
MAX_REVIEW_REPORTS = 12
MAX_REVIEW_FINDINGS = 50

CONFIG_RELATIVE_PATH = ".aiworkhub/quality.json"
# NF-2026-02834: opt-in, absent means false. Read by low_debt_policy_refusal.
LOW_DEBT_POLICY_KEY = "low_confirmed_is_debt"
MAX_AFFECTED_PATHS = 200
MAX_SUMMARY_CHARS = 2000
# NF-2026-02549: a quality.json check may declare its own ``timeout_seconds``
# within this inclusive range; a timed-out check carries this failure class.
MIN_CHECK_TIMEOUT_SECONDS = 1
MAX_CHECK_TIMEOUT_SECONDS = 3600
FAILURE_CLASS_TIMEOUT = "timeout"
DEFAULT_COMMAND_TIMEOUT_SECONDS = 300
MAX_CHECK_PATH_PATTERNS = 64
MAX_CHECK_PATH_PATTERN_BYTES = 256
MAX_NORMALIZED_REPORT_BYTES = 8 * 1024 * 1024
DECLARED_REPORT_FORMATS = frozenset(
    {
        "sarif",
        "junit_xml",
        "coverage_json",
        "benchmark_json",
        "ai_reviewer_findings",
    }
)
DESTRUCTIVE_SOURCE_SUFFIXES = frozenset({".py", ".js", ".jsx", ".ts", ".tsx", ".sh", ".bash"})
# NF-2026-01125: an extensionless script is measured like the language its
# shebang names. Only the first line of the baseline file is read, bounded.
DESTRUCTIVE_SHEBANG_MAX_BYTES = 256
_SHEBANG_INTERPRETER_SUFFIXES = {
    "python": ".py",
    "bash": ".sh",
    "sh": ".sh",
    "zsh": ".sh",
    "dash": ".sh",
    "node": ".js",
    "ruby": ".rb",
    "perl": ".pl",
}
_SHEBANG_VERSION_RE = re.compile(r"[0-9][0-9.]*$")


def destructive_shebang_suffix(path: Path | str) -> str:
    """Map an extensionless script's shebang interpreter to a source suffix.

    Handles ``#!/usr/bin/env X`` (options such as ``-S`` and ``NAME=value``
    assignments are skipped) and ``#!/path/to/X``; a trailing version is
    stripped (``python3.12`` -> ``python``). Returns ``""`` when the file is
    unreadable, has no shebang, or names an unknown interpreter.
    """
    try:
        with Path(path).open("rb") as handle:
            head = handle.read(DESTRUCTIVE_SHEBANG_MAX_BYTES)
    except OSError:
        return ""
    if not head.startswith(b"#!"):
        return ""
    line = head[2:].split(b"\n", 1)[0].decode("utf-8", errors="replace")
    tokens = line.split()
    if not tokens:
        return ""
    interpreter = tokens[0].rsplit("/", 1)[-1]
    if interpreter == "env":
        operands = [
            token for token in tokens[1:]
            if not token.startswith("-") and "=" not in token
        ]
        if not operands:
            return ""
        interpreter = operands[0].rsplit("/", 1)[-1]
    interpreter = _SHEBANG_VERSION_RE.sub("", interpreter)
    return _SHEBANG_INTERPRETER_SUFFIXES.get(interpreter, "")


DESTRUCTIVE_MIN_BASELINE_LINES = 200
DESTRUCTIVE_MIN_REMOVED_LINES = 100
DESTRUCTIVE_MAX_RETAINED_RATIO = 0.50
DESTRUCTIVE_MIN_PUBLIC_SYMBOLS = 4
DESTRUCTIVE_MAX_RETAINED_SYMBOL_RATIO = 0.50

# When an evidence summary exceeds the cap it must SAY it was cut, and a
# FAILING check must keep the TAIL of its output: test runners print the
# passing lines first and the one line that says what broke last, so a
# head-only cut discards exactly the cause. The retained window for a failure
# is head+tail with a marked elision (the tail is always preserved); a
# non-failing summary keeps the head. Either way the field carries an explicit
# notice so a reader can tell short output from cut output.
SUMMARY_TRUNCATION_MARKER = "AIWORKHUB_SUMMARY_TRUNCATED"


SUMMARY_FAILURE_MARKERS = (
    "failed with exit code",
    "not ok",
    "✖",
    "AssertionError",
    "Error:",
    # doctest
    "ERROR:",
    "TEST CASE:",
    # ctest / pytest (``FAILED`` covers ``FAILED tests/x.py::t`` and
    # ``The following tests FAILED:``; ``***Failed`` is ctest's per-test line)
    "FAILED",
    "***Failed",
    # python
    "Traceback",
    # compilers / linkers
    "error:",
    "fatal error",
    "undefined reference",
)
# Patterns that need an anchor or digits: pytest's ``E   `` detail lines at the
# start of a line, and MSVC's ``error C2065`` style codes. Case-sensitive.
_SUMMARY_FAILURE_LINE_RE = re.compile(r"^E   |error C\d+")
SUMMARY_FAILURE_EXIT_LINE = "failed with exit code"
SUMMARY_FAILURE_CONTEXT_LINES = 2


def _is_failure_line(line: str) -> bool:
    """True when ``line`` names a failure or a diagnostic."""

    return any(marker in line for marker in SUMMARY_FAILURE_MARKERS) or (
        _SUMMARY_FAILURE_LINE_RE.search(line) is not None
    )


def _failure_marker_block(
    text: str, *, budget: int, context_budget: int | None = None
) -> str:
    """Return the failure-marker lines of ``text`` with context, within ``budget``.

    Exit-code lines claim their full window first. Every other marker line is
    then kept bare, in original order (first error first), up to ``budget``.
    Context windows are added last, in the same priority order, only while the
    block stays within ``context_budget`` (default ``budget``), so context never
    crowds out a later marker line. Output keeps the original line order.
    """

    lines = text.splitlines()
    marked = [index for index, line in enumerate(lines) if _is_failure_line(line)]
    exit_marked = [i for i in marked if SUMMARY_FAILURE_EXIT_LINE in lines[i]]
    exit_set = set(exit_marked)
    ordered = exit_marked + [i for i in marked if i not in exit_set]
    soft = budget if context_budget is None else max(0, min(budget, context_budget))
    emitted: set[int] = set()

    def render(indices: set[int]) -> str:
        parts: list[str] = []
        previous = -2
        for j in sorted(indices):
            if j != previous + 1 and parts:
                parts.append("...\n")
            parts.append(f"{lines[j]}\n")
            previous = j
        return "".join(parts)

    def window(index: int) -> set[int]:
        low = max(0, index - SUMMARY_FAILURE_CONTEXT_LINES)
        high = min(len(lines), index + SUMMARY_FAILURE_CONTEXT_LINES + 1)
        return set(range(low, high))

    def try_add(extra: set[int], limit: int) -> int:
        candidate = render(emitted | extra)
        if len(candidate) <= limit:
            emitted.update(extra)
            return len(candidate)
        return -1

    for index in exit_marked:
        try_add(window(index), soft)
    used = len(render(emitted))
    for index in ordered:
        if used >= budget:
            break
        if index not in emitted:
            added = try_add({index}, budget)
            if added >= 0:
                used = added
    for index in ordered:
        if len(render(emitted)) >= soft:
            break
        try_add(window(index), soft)
    return render(emitted)


def _bounded_summary(
    text: str, *, status: str = "", limit: int = MAX_SUMMARY_CHARS
) -> str:
    """Bound a summary to ``limit`` (default ``MAX_SUMMARY_CHARS``), marking a real cut.

    A failing check keeps the lines that name a failure (with context when it
    fits) first, then the head and tail, so the line that says what broke
    survives; any truncated result carries :data:`SUMMARY_TRUNCATION_MARKER`,
    so a reader can never mistake cut output for short output. The elision note
    only claims ``failure lines above`` when a non-empty failure block was
    really emitted ahead of it (NF-2026-02549).
    """

    if len(text) <= limit:
        return text
    if status == STATUS_FAILED:
        dropped = len(text) - limit
        head_len = tail_len = 0
        note = ""
        block = ""
        block_head = f"[{SUMMARY_TRUNCATION_MARKER}: failure lines]\n"
        block_tail = "[end failure lines]\n"
        wrap = len(block_head) + len(block_tail)
        # The total length is exactly ``limit`` regardless of convergence; the
        # loop only refines the reported ``dropped`` count.
        for _ in range(4):
            note = (
                f"\n[{SUMMARY_TRUNCATION_MARKER}: {dropped} characters elided from "
                "head/tail window; failure lines above]\n"
            )
            room = max(0, limit - len(note))
            # The failure block may exceed half the room when its marker
            # lines need it, but head+tail always keep a floor of the room.
            hard = room - wrap - room // 5
            inner = ""
            if hard > 0:
                inner = _failure_marker_block(
                    text, budget=hard, context_budget=max(0, room // 2 - wrap)
                )
            if inner.strip():
                block = block_head + inner + block_tail
            else:
                block = ""
                note = (
                    f"\n[{SUMMARY_TRUNCATION_MARKER}: {dropped} characters elided "
                    "from head/tail window; no diagnostic line recognised]\n"
                )
                room = max(0, limit - len(note))
            available = max(0, room - len(block))
            head_len = available // 4
            tail_len = available - head_len
            recomputed = len(text) - head_len - tail_len
            if recomputed == dropped:
                break
            dropped = recomputed
        tail = text[len(text) - tail_len:] if tail_len else ""
        return block + text[:head_len] + note + tail
    note = f"\n[{SUMMARY_TRUNCATION_MARKER}: head retained]"
    available = max(0, limit - len(note))
    return text[:available] + note

# Repository-declared checks are intentionally broader than ordinary CI
# labels.  This lets a repository make CodeQL/Semgrep/SAST, dependency,
# secret, memory-safety and robustness checks first-class completion gates
# instead of disguising them as ``lint``.
DECLARED_CHECK_KINDS = frozenset(
    {
        "build",
        "test",
        "lint",
        "typecheck",
        "static_analysis",
        "security",
        "dependency",
        "secret_scan",
        "coverage",
        "benchmark",
        "memory_safety",
        "robustness",
    }
)

# Bounded, exact manifest/config paths used for language/tool detection.
# No globbing, no directory walks -- every entry is an exact repo-relative path.
_LANGUAGE_MANIFESTS: dict[str, tuple[str, ...]] = {
    "python": ("pyproject.toml", "setup.py", "setup.cfg", "requirements.txt", "Pipfile"),
    "node": ("package.json",),
    "rust": ("Cargo.toml",),
    "go": ("go.mod",),
    "java": (
        "pom.xml",
        "build.gradle",
        "build.gradle.kts",
        "settings.gradle",
        "settings.gradle.kts",
    ),
    "c_cpp": ("CMakeLists.txt", "Makefile"),
    "dotnet": tuple(),  # no fixed name: detect_languages scans the root once for project files
    "dart": ("pubspec.yaml",),
    "php": ("composer.json",),
    "ruby": ("Gemfile",),
    "platformio": ("platformio.ini",),
}

# Bounded, exact tool-config paths -- presence implies the tool is "declared"
# even if the binary itself must still be probed for availability.
_TOOL_CONFIGS: dict[str, tuple[str, ...]] = {
    "pytest": ("pytest.ini", "pyproject.toml", "setup.cfg", "tox.ini"),
    "ruff": ("ruff.toml", ".ruff.toml", "pyproject.toml"),
    "mypy": ("mypy.ini", ".mypy.ini", "pyproject.toml", "setup.cfg"),
    "eslint": (".eslintrc.json", ".eslintrc.js", ".eslintrc", "eslint.config.js", "package.json"),
    "jest": ("jest.config.js", "jest.config.ts", "package.json"),
    "tsc": ("tsconfig.json",),
    "cargo": ("Cargo.toml",),
    "semgrep": (".semgrep.yml", ".semgrep.yaml"),
    "gitleaks": (".gitleaks.toml",),
}

# Risk-based policy metadata for optional gates. Absence of the underlying
# tool/config is reported as not_available -- never counted as a pass.
OPTIONAL_GATES: dict[str, dict[str, Any]] = {
    "semgrep": {"category": "static_analysis", "risk_tier": "medium", "blocking_by_default": False},
    "osv": {"category": "dependency_vulnerability", "risk_tier": "high", "blocking_by_default": False},
    "gitleaks": {"category": "secret_scan", "risk_tier": "high", "blocking_by_default": False},
    "codeql": {"category": "static_analysis", "risk_tier": "medium", "blocking_by_default": False},
    "mutation": {"category": "test_quality", "risk_tier": "low", "blocking_by_default": False},
    "sanitizer": {"category": "memory_safety", "risk_tier": "high", "blocking_by_default": False},
    "fuzz": {"category": "robustness", "risk_tier": "medium", "blocking_by_default": False},
}


class MalformedConfigError(ValueError):
    """Raised when repo-local .aiworkhub/quality.json fails closed."""


@dataclass(frozen=True)
class EvidenceCheck:
    """One canonical evidence-schema entry."""

    check_id: str
    kind: str
    status: str
    command: tuple[str, ...] = field(default_factory=tuple)
    executed_command: tuple[str, ...] = field(default_factory=tuple)
    command_resolution: str = "declared"
    duration_seconds: float = 0.0
    affected_paths: tuple[str, ...] = field(default_factory=tuple)
    summary: str = ""
    provenance: str = ""
    error: str = ""
    timed_out: bool = False
    failure_class: str = ""
    # NF-2026-02794: the host-slot wait of an executed declared command, as
    # ``host_heavy_slots`` stamped it on the execution receipt (sorted items;
    # empty / ``None`` for an immediate acquire, a light command or a reuse).
    host_slot_wait: tuple[tuple[str, Any], ...] = ()
    host_slot_wait_seconds: float | None = None
    # NF-2026-02804: DECLARED_CHECK_SANDBOXED or HOST_UNSANDBOXED for a
    # declared check; empty for every row that executes no candidate command.
    execution_isolation: str = ""

    def __post_init__(self) -> None:
        if self.status not in VALID_STATUSES:
            raise MalformedConfigError(f"invalid status: {self.status!r}")

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "schema_id": SCHEMA_ID,
            "check_id": self.check_id,
            "kind": self.kind,
            "status": self.status,
            "command": list(self.command),
            "command_identity": " ".join(self.command) if self.command else "",
            "executed_command": list(self.executed_command),
            "executed_command_identity": (
                " ".join(self.executed_command) if self.executed_command else ""
            ),
            "command_resolution": self.command_resolution,
            "duration_seconds": round(self.duration_seconds, 6),
            "affected_paths": list(self.affected_paths[:MAX_AFFECTED_PATHS]),
            "summary": _bounded_summary(self.summary, status=self.status),
            "provenance": _bounded_summary(self.provenance),
            "error": self.error,
            "timed_out": self.timed_out,
            "failure_class": self.failure_class,
        }
        # Only a measured wait adds keys, so every other row stays byte-identical.
        if self.host_slot_wait:
            payload["host_slot_wait"] = dict(self.host_slot_wait)
        if self.host_slot_wait_seconds is not None:
            payload["host_slot_wait_seconds"] = self.host_slot_wait_seconds
        # NF-2026-02804: only an executed (or reused) declared check carries it.
        if self.execution_isolation:
            payload["execution_isolation"] = self.execution_isolation
        return payload


def resolve_risk_profile(
    requested_tier: str = RISK_LOW,
    *,
    signals: Iterable[str] = (),
) -> dict[str, Any]:
    """Return one monotonic, deterministic quality-risk profile.

    A caller may request a stricter tier, but it cannot use ``requested_tier``
    to lower the floor implied by observed signals. Unknown tiers/signals fail
    closed instead of silently becoming low risk.
    """

    if requested_tier not in _RISK_RANK:
        raise MalformedConfigError(f"unknown risk tier: {requested_tier!r}")
    normalized_signals = tuple(sorted(dict.fromkeys(str(value) for value in signals)))
    unknown = sorted(set(normalized_signals) - set(_RISK_SIGNAL_FLOORS))
    if unknown:
        raise MalformedConfigError("unknown risk signal(s): " + ",".join(unknown))
    effective = requested_tier
    for signal in normalized_signals:
        floor = _RISK_SIGNAL_FLOORS[signal]
        if _RISK_RANK[floor] > _RISK_RANK[effective]:
            effective = floor
    profile = dict(_RISK_PROFILES[effective])
    profile.update(
        {
            "schema_id": VERDICT_SCHEMA_ID,
            "requested_tier": requested_tier,
            "effective_tier": effective,
            "signals": list(normalized_signals),
        }
    )
    profile["required_reviewer_lenses"] = list(profile["required_reviewer_lenses"])
    return profile


def _check_payload(check: EvidenceCheck | Mapping[str, Any]) -> dict[str, Any]:
    if isinstance(check, EvidenceCheck):
        return check.to_dict()
    if not isinstance(check, Mapping):
        raise MalformedConfigError("quality check must be an EvidenceCheck or mapping")
    check_id = check.get("check_id")
    kind = check.get("kind")
    status = check.get("status")
    if not isinstance(check_id, str) or not check_id.strip():
        raise MalformedConfigError("quality check missing non-empty check_id")
    if not isinstance(kind, str) or not kind.strip():
        raise MalformedConfigError(f"quality check {check_id!r} missing kind")
    if status not in VALID_STATUSES:
        raise MalformedConfigError(f"quality check {check_id!r} has invalid status")
    payload = {
        "check_id": check_id,
        "kind": kind,
        "status": status,
        "summary": _bounded_summary(str(check.get("summary") or ""), status=str(status)),
        "provenance": _bounded_summary(str(check.get("provenance") or "")),
    }
    if check.get("timed_out") is True:
        # NF-2026-02549: a typed timeout survives the mapping path too.
        payload["timed_out"] = True
        payload["failure_class"] = str(check.get("failure_class") or FAILURE_CLASS_TIMEOUT)
        payload["error"] = str(check.get("error") or "")
    return payload


# NF-2026-00663: the second (launcher-receipt) finding normaliser derives every
# key it emits from the reviewer boundary's own finding-key constants instead of
# a hand-maintained vocabulary, so a key added there cannot be silently dropped
# here (the root of NF-2026-00600). Keys this normaliser sets explicitly:
_REVIEWER_FINDING_EXPLICIT_KEYS = frozenset(
    {"id", "severity", "disposition", "actionable", "category", "summary", "evidence"}
)
# Free-text fields carried through verbatim when present.
_REVIEWER_FINDING_STRUCTURED_TEXT_FIELDS = tuple(
    sorted(
        quality_reviewer.QUALITY_REVIEW_FINDING_REQUIRED_KEYS
        - _REVIEWER_FINDING_EXPLICIT_KEYS
    )
)
# Optional over-build remedy fields (evidence_reference is a mapping, handled apart).
_REVIEWER_FINDING_REMEDY_FIELDS = tuple(
    sorted(
        quality_reviewer.QUALITY_REVIEW_FINDING_KEYS
        - quality_reviewer.QUALITY_REVIEW_FINDING_REQUIRED_KEYS
        - {"evidence_reference"}
    )
)


def normalize_reviewer_reports(
    reports: Iterable[Mapping[str, Any]],
) -> tuple[list[dict[str, Any]], list[str]]:
    """Normalize read-only reviewer evidence; never accept reviewer verdicts.

    Reports carry findings only. Any supplied ``verdict``/``passed`` field is
    ignored deliberately: final status belongs to :func:`fold_quality_verdict`.
    Malformed reports become bounded schema blockers rather than exceptions.
    """

    normalized: list[dict[str, Any]] = []
    errors: list[str] = []
    report_rows = list(reports)
    if len(report_rows) > MAX_REVIEW_REPORTS:
        errors.append("reviewer_schema:too_many_reports")
    for index, report in enumerate(report_rows[:MAX_REVIEW_REPORTS]):
        if not isinstance(report, Mapping):
            errors.append(f"reviewer_schema:{index}:not_object")
            continue
        lens = report.get("lens")
        provider = report.get("provider")
        findings = report.get("findings")
        if lens not in JUDGMENT_LENSES:
            errors.append(f"reviewer_schema:{index}:invalid_lens")
            continue
        if not isinstance(provider, str) or not provider.strip():
            errors.append(f"reviewer_schema:{index}:provider_missing")
            continue
        if report.get("read_only") is not True or report.get("can_mutate_repo") is not False:
            errors.append(f"reviewer_schema:{index}:not_read_only")
            continue
        if not isinstance(findings, list) or len(findings) > MAX_REVIEW_FINDINGS:
            errors.append(f"reviewer_schema:{index}:findings_invalid")
            continue
        clean_findings: list[dict[str, Any]] = []
        malformed = False
        for finding_index, finding in enumerate(findings):
            if not isinstance(finding, Mapping):
                errors.append(f"reviewer_schema:{index}:{finding_index}:not_object")
                malformed = True
                continue
            severity = finding.get("severity")
            finding_id = finding.get("id")
            summary = finding.get("summary")
            evidence = finding.get("evidence")
            disposition = finding.get(
                "disposition", FINDING_DISPOSITION_DEFECT
            )
            if severity not in VALID_SEVERITIES:
                errors.append(f"reviewer_schema:{index}:{finding_index}:invalid_severity")
                malformed = True
                continue
            if not isinstance(finding_id, str) or not finding_id.strip():
                errors.append(f"reviewer_schema:{index}:{finding_index}:id_missing")
                malformed = True
                continue
            if not isinstance(summary, str) or not summary.strip():
                errors.append(f"reviewer_schema:{index}:{finding_index}:summary_missing")
                malformed = True
                continue
            if not isinstance(evidence, str) or not evidence.strip():
                errors.append(f"reviewer_schema:{index}:{finding_index}:evidence_missing")
                malformed = True
                continue
            if disposition not in VALID_FINDING_DISPOSITIONS:
                errors.append(
                    f"reviewer_schema:{index}:{finding_index}:invalid_disposition"
                )
                malformed = True
                continue
            if (
                disposition != FINDING_DISPOSITION_DEFECT
                and severity != SEVERITY_LOW
            ):
                errors.append(
                    f"reviewer_schema:{index}:{finding_index}:"
                    "nondefect_severity_must_be_low"
                )
                malformed = True
                continue
            normalized_finding: dict[str, Any] = {
                "id": finding_id[:200],
                "severity": str(severity),
                "disposition": str(disposition),
                "actionable": disposition == FINDING_DISPOSITION_DEFECT,
                "summary": summary[:MAX_SUMMARY_CHARS],
                "evidence": evidence[:MAX_SUMMARY_CHARS],
            }
            # The reviewer boundary (quality_reviewer.normalize_packet_findings)
            # already stamped a canonical category on every finding and, for
            # over-build findings, a replacement/removable_surface remedy.  The
            # launcher final receipt schema requires ``category`` on every
            # finding and permits the two remedy fields, so this second
            # normalization must carry them through verbatim rather than
            # silently dropping them (NF-2026-00600).  A missing category
            # defaults to "general" exactly like the reviewer boundary; a
            # malformed type or an unknown category value fails the report
            # closed instead of forging a canonical field.
            category_value = finding.get("category", "general")
            if not isinstance(category_value, str):
                errors.append(
                    f"reviewer_schema:{index}:{finding_index}:category_invalid"
                )
                malformed = True
                continue
            category = category_value.strip() or "general"
            if category not in quality_reviewer.FINDING_CATEGORIES:
                errors.append(
                    f"reviewer_schema:{index}:{finding_index}:category_invalid"
                )
                malformed = True
                continue
            normalized_finding["category"] = category
            structured_text = _REVIEWER_FINDING_STRUCTURED_TEXT_FIELDS
            invalid_structured = False
            for field_name in structured_text:
                if field_name not in finding:
                    continue
                field_value = finding.get(field_name)
                if not isinstance(field_value, str):
                    errors.append(
                        f"reviewer_schema:{index}:{finding_index}:"
                        f"{field_name}_invalid"
                    )
                    malformed = True
                    invalid_structured = True
                    break
                normalized_finding[field_name] = field_value[:MAX_SUMMARY_CHARS]
            if invalid_structured:
                continue
            if "confidence" in normalized_finding and normalized_finding[
                "confidence"
            ] not in {"low", "medium", "high"}:
                errors.append(
                    f"reviewer_schema:{index}:{finding_index}:confidence_invalid"
                )
                malformed = True
                continue
            if "evidence_level" in normalized_finding and normalized_finding[
                "evidence_level"
            ] not in {level.name.lower() for level in evidence_levels.EvidenceLevel}:
                errors.append(
                    f"reviewer_schema:{index}:{finding_index}:evidence_level_invalid"
                )
                malformed = True
                continue
            # Preserve the canonical over-build remedy fields.  Only a
            # well-typed, non-empty string survives; a non-string fails the
            # report closed.  The over-build category<->remedy requirement is
            # enforced upstream at the reviewer boundary, so this boundary keeps
            # the accepted remedy verbatim without re-deriving diff scope.
            invalid_remedy = False
            for remedy_field in _REVIEWER_FINDING_REMEDY_FIELDS:
                if remedy_field not in finding:
                    continue
                remedy_value = finding.get(remedy_field)
                if not isinstance(remedy_value, str):
                    errors.append(
                        f"reviewer_schema:{index}:{finding_index}:"
                        f"{remedy_field}_invalid"
                    )
                    malformed = True
                    invalid_remedy = True
                    break
                remedy_text = remedy_value.strip()
                if remedy_text:
                    normalized_finding[remedy_field] = remedy_text[:MAX_SUMMARY_CHARS]
            if invalid_remedy:
                continue
            evidence_reference = finding.get("evidence_reference")
            if evidence_reference is not None:
                if not isinstance(evidence_reference, Mapping) or str(
                    evidence_reference.get("kind") or ""
                ) not in {"source", "test_target", "check"}:
                    errors.append(
                        f"reviewer_schema:{index}:{finding_index}:"
                        "evidence_reference_invalid"
                    )
                    malformed = True
                    continue
                normalized_finding["evidence_reference"] = dict(evidence_reference)
            clean_findings.append(normalized_finding)
        if malformed:
            continue
        normalized.append(
            {
                "lens": str(lens),
                "provider": provider.strip()[:200],
                "read_only": True,
                "can_mutate_repo": False,
                "findings": clean_findings,
            }
        )
    return normalized, errors


BLIND_BRANCH_OVERLAY_UNREACHABLE = "overlay_unreachable"
BLIND_BRANCH_PROCESS_LIMIT = "process_limit"
BLIND_BRANCH_ZERO_TELEMETRY = "zero_telemetry"


def inspected_report_hashes_bound(
    report: Mapping[str, Any], changed_path_hashes: Mapping[str, Any] | None
) -> bool:
    """True when ``report`` proves it read the candidate's sealed bytes.

    NF-2026-01140: every ``inspected_files`` row must carry the candidate's own
    hash for its path (:func:`inspected_hashes_match_candidate`) and the list
    must name every sealed path (:func:`reviewer_report_missing_paths`). Missing,
    partial, mismatching or absent hashes are not bound. No I/O.
    """

    return inspected_hashes_match_candidate(
        report, changed_path_hashes
    ) and not reviewer_report_missing_paths(report, changed_path_hashes)


def reviewer_report_blind_branch(
    report: Mapping[str, Any],
    *,
    disposed_finding_ids: frozenset[str] = frozenset(),
    overlay_unreachable_reviewers: frozenset[str] = frozenset(),
    candidate_changed_path_hashes: Mapping[str, Any] | None = None,
) -> str | None:
    """The branch that makes a report blind, or ``None`` when none fires.

    Returns ``BLIND_BRANCH_OVERLAY_UNREACHABLE``, ``BLIND_BRANCH_PROCESS_LIMIT``
    or ``BLIND_BRANCH_ZERO_TELEMETRY``, checked in that order. NF-2026-01140:
    when the report's inspected-file hashes are bound to the candidate
    (:func:`inspected_report_hashes_bound`), only the zero-telemetry branch
    does not fire. The overlay-unreachable branch (NF-2026-02308) is the hub's
    own audit-ledger measurement and is never overridden by report-supplied
    hashes: the review packet hands the reviewer those exact hashes, so a blind
    reviewer would just echo them. The process-limit branch also still fires.
    Missing or mismatching hashes keep every branch. No I/O.
    """

    bound = inspected_report_hashes_bound(report, candidate_changed_path_hashes)
    if overlay_unreachable_reviewers:
        stamped = report.get("reviewer_request_id")
        if isinstance(stamped, str) and stamped in overlay_unreachable_reviewers:
            return BLIND_BRANCH_OVERLAY_UNREACHABLE
    findings = report.get("findings")
    if isinstance(findings, list) and findings:
        all_process_limit = True
        undisposed = False
        for finding in findings:
            if not isinstance(finding, Mapping):
                all_process_limit = False
                break
            if finding.get("disposition") != FINDING_DISPOSITION_PROCESS_LIMIT:
                all_process_limit = False
                break
            raw_id = finding.get("id")
            if not isinstance(raw_id, str) or (
                f"reviewer:{report.get('lens')}:{raw_id[:200]}"
                not in disposed_finding_ids
            ):
                undisposed = True
        if all_process_limit and undisposed:
            return BLIND_BRANCH_PROCESS_LIMIT
    usage = report.get("usage")
    if not bound and isinstance(usage, Mapping):
        if (
            usage.get("usage_observed") is False
            and usage.get("input_tokens") == 0
            and usage.get("output_tokens") == 0
        ):
            return BLIND_BRANCH_ZERO_TELEMETRY
    return None


#: NF-2026-01189: the one gate-check family whose id names its own path
#: (``builtin:syntax:<relative path>``), so a correction's paths decide it.
CORRECTABLE_GATE_CHECK_PREFIX = "builtin:syntax:"
#: Rows of a sealed gate read; a longer list is truncated, which only drops ids.
MAX_CORRECTABLE_GATE_ROWS = 512


def correction_gate_check_ids(
    sealed_gate: Any, corrected_paths: Iterable[str]
) -> frozenset[str]:
    """NF-2026-01189: sealed-FAILED ``builtin:syntax`` checks on a corrected path.

    ``sealed_gate`` is the candidate's own sealed ``quality_gate`` record. An id
    is returned only when its sealed row FAILED and the path it names is one the
    validated correction changed, so a check that never failed, or sits on an
    untouched path, can never be named. Absent, malformed or empty input yields
    the empty set (no lift). Whether the check is green NOW is measured later,
    by :func:`fold_quality_verdict`, never here. No I/O.
    """

    rows = sealed_gate.get("checks") if isinstance(sealed_gate, Mapping) else None
    paths = frozenset(path for path in corrected_paths if isinstance(path, str) and path)
    if not isinstance(rows, (list, tuple)) or not paths:
        return frozenset()
    ids: set[str] = set()
    for row in rows[:MAX_CORRECTABLE_GATE_ROWS]:
        check_id = row.get("check_id") if isinstance(row, Mapping) else None
        if (
            isinstance(check_id, str)
            and check_id.startswith(CORRECTABLE_GATE_CHECK_PREFIX)
            and row.get("status") == STATUS_FAILED
            and check_id[len(CORRECTABLE_GATE_CHECK_PREFIX) :] in paths
        ):
            ids.add(check_id)
    return frozenset(ids)


def report_correction_cleared_checks(
    report: Any, corrected_gate_check_ids: Iterable[str]
) -> tuple[str, ...]:
    """NF-2026-01189: the corrected checks that account for ALL of ``report``'s findings.

    Non-empty only when the report has findings and EVERY one is a
    ``process_limit`` finding whose ``evidence_reference`` is a ``check`` naming
    an id in ``corrected_gate_check_ids``: then the report's blindness is
    provably the corrected check's. One finding of any other kind, one citing
    another check or nothing, or no findings at all returns ``()``. No I/O.
    """

    ids = frozenset(corrected_gate_check_ids or ())
    findings = report.get("findings") if isinstance(report, Mapping) else None
    if not ids or not isinstance(findings, list) or not findings:
        return ()
    cited: set[str] = set()
    for finding in findings:
        if (
            not isinstance(finding, Mapping)
            or finding.get("disposition") != FINDING_DISPOSITION_PROCESS_LIMIT
        ):
            return ()
        reference = finding.get("evidence_reference")
        check_id = (
            reference.get("check_id")
            if isinstance(reference, Mapping) and reference.get("kind") == "check"
            else None
        )
        if not isinstance(check_id, str) or check_id not in ids:
            return ()
        cited.add(check_id)
    return tuple(sorted(cited))


def reviewer_report_could_not_inspect(
    report: Mapping[str, Any],
    *,
    disposed_finding_ids: frozenset[str] = frozenset(),
    overlay_unreachable_reviewers: frozenset[str] = frozenset(),
    candidate_changed_path_hashes: Mapping[str, Any] | None = None,
) -> bool:
    """Detect a positive signal that a reviewer could not inspect its packet.

    Two affirmative signals mark a report as blind rather than merely
    low-signal:

    * every finding carries ``disposition: process_limit`` -- the reviewer
      itself reporting it was prevented from inspecting -- and at least one of
      them is not named in ``disposed_finding_ids`` (a process_limit finding a
      manager dismissed with bound counter-evidence, NF-2026-01762); or
    * ``usage`` telemetry is present and records zero activity
      (``usage_observed: false`` with ``input_tokens: 0`` and
      ``output_tokens: 0``).

    Missing telemetry is unknown, never blindness: a report with no ``usage``
    field keeps satisfying its lens. This function performs no I/O and never
    requires proof of inspection.

    ``overlay_unreachable_reviewers`` (NF-2026-02308) are reviewer request ids
    the HUB measured, from their own authenticated MCP audit ledger
    (``reviewer_hub_inspection``), as never having read the candidate. A report
    stamped by the caller with one of those ids is blind whatever it found.
    Omitted, this is exactly the rule above.

    NF-2026-01140: ``candidate_changed_path_hashes`` lets a report whose
    inspected-file hashes all match the candidate escape the zero-telemetry
    branch only (:func:`reviewer_report_blind_branch`). The overlay-unreachable
    stamp is the hub's own audit-ledger measurement, and the review packet
    hands the reviewer the candidate's hashes, so copied hashes cannot clear it.
    Zero telemetry on a sealed report is a telemetry gap, not blindness: the
    submit gate already measured the candidate read (NF-2026-01061).
    """

    return (
        reviewer_report_blind_branch(
            report,
            disposed_finding_ids=disposed_finding_ids,
            overlay_unreachable_reviewers=overlay_unreachable_reviewers,
            candidate_changed_path_hashes=candidate_changed_path_hashes,
        )
        is not None
    )


#: The report field a reviewer may use to name the candidate files it read, as
#: ``[{"path": ..., "sha256": ...}]`` rows (NF-2026-01039).
REVIEWER_INSPECTED_FILES_KEY = "inspected_files"
#: Bound on the rows :func:`inspected_hashes_match_candidate` will consider.
MAX_REVIEWER_INSPECTED_FILES = 4096
#: NF-2026-01068: the lens/reviewer STATE every surface (accept preview, accept,
#: review packet, reviewer automation) shows for a reviewer whose own sealed
#: report is blind by :func:`blind_reviewer_lenses` -- never accepted/usable.
REVIEWER_LENS_STATE_COULD_NOT_INSPECT = "could_not_inspect"


def inspected_hashes_match_candidate(
    report: Mapping[str, Any], changed_path_hashes: Mapping[str, Any] | None
) -> bool:
    """True when the report's ``inspected_files`` are bound to the candidate.

    Every hashed row must name a sealed changed path with a content hash EQUAL
    to the candidate's ``changed_path_hashes`` entry, and there must be at
    least one such row. A missing, malformed, oversized or mismatching list is
    no evidence.

    NF-2026-03001: a row ``{path, sha256: null}`` is the deletion marker for a
    path the packet lists as deleted (no bytes to hash; the submit check
    admitted it).  It binds nothing and counts for nothing, but it does not
    spoil the list -- unless its path IS a hashed sealed path, where a null
    hash is a missing hash and the list is unbound.
    """

    if not isinstance(changed_path_hashes, Mapping) or not changed_path_hashes:
        return False
    rows = report.get(REVIEWER_INSPECTED_FILES_KEY)
    if not isinstance(rows, list) or not rows or len(rows) > MAX_REVIEWER_INSPECTED_FILES:
        return False
    bound = 0
    for row in rows:
        if not isinstance(row, Mapping):
            return False
        path = row.get("path")
        digest = row.get("sha256")
        if not isinstance(path, str):
            return False
        expected = changed_path_hashes.get(path)
        if digest is None and "sha256" in row and expected is None:
            continue
        if not isinstance(digest, str) or not digest:
            return False
        if not isinstance(expected, str) or expected != digest:
            return False
        bound += 1
    return bound > 0


def empty_findings_report_unbound(
    report: Mapping[str, Any],
    *,
    candidate_reads_measured: bool = False,
    changed_path_hashes: Mapping[str, Any] | None = None,
) -> bool:
    """An empty-findings report with no candidate-bound inspection evidence.

    NF-2026-01039: a report saying only ``findings: []`` is bound to its target
    by the receipt, but nothing in it proves the reviewer READ the candidate --
    the measured case was one byte-identical empty report counted as verified
    on two different cards. Such a report is blind unless
    ``candidate_reads_measured`` -- the hub's own authenticated audit ledger
    measured a successful candidate-overlay read of a sealed CHANGED path
    (``reviewer_hub_inspection._changed_path_reads_measured``).

    The report's ``inspected_files`` may only corroborate that read: the review
    packet hands the reviewer the exact ``changed_path_hashes``, so copied
    hashes prove nothing on their own. When the report does carry
    ``inspected_files`` they must equal the sealed hashes
    (:func:`inspected_hashes_match_candidate`); a contradicting list is blind.

    A report with at least one finding (or no ``findings`` list at all) is not
    judged here: it keeps :func:`reviewer_report_could_not_inspect`. No I/O.
    """

    if not isinstance(report, Mapping):
        return False
    findings = report.get("findings")
    if not isinstance(findings, list) or findings:
        return False
    if candidate_reads_measured is not True:
        return True
    if REVIEWER_INSPECTED_FILES_KEY in report:
        return not inspected_hashes_match_candidate(report, changed_path_hashes)
    return False


#: Blind-report reason codes (NF-2026-01056). ``reviewer_could_not_inspect`` is
#: the pre-existing affirmative signal of :func:`reviewer_report_could_not_inspect`.
REVIEWER_BLIND_COULD_NOT_INSPECT = "reviewer_could_not_inspect"
#: The report's ``inspected_files`` are absent or do not equal the candidate's
#: ``changed_path_hashes`` (:func:`inspected_hashes_match_candidate`).
REVIEWER_BLIND_UNBOUND_TO_CANDIDATE = "reviewer_report_unbound_to_candidate"
#: The report's canonical body digest equals one the same reviewer provider
#: sealed for a DIFFERENT candidate.
REVIEWER_BLIND_CONSTANT_ACROSS_CANDIDATES = "reviewer_report_constant_across_candidates"
#: Report keys the HUB stamps or measures, never part of the reviewer's body.
_REVIEWER_REPORT_UNSIGNED_KEYS = frozenset({"reviewer_request_id", "replay", "usage"})
#: Bound on the per-provider digests :func:`reviewer_report_blind_reasons` reads.
MAX_PRIOR_REVIEWER_REPORT_DIGESTS = 4096


def reviewer_report_body_digest(report: Any) -> str:
    """sha256 of the reviewer-written body of ``report`` in canonical JSON.

    Hub stamps and telemetry (``reviewer_request_id``, ``replay``, ``usage``)
    are excluded so two runs that returned the same bytes digest identically.
    A non-mapping or non-JSON report has no digest (``""``): unknown, so it can
    never be matched as constant -- it is judged by every other rule instead.
    """

    if not isinstance(report, Mapping):
        return ""
    body = {
        key: value
        for key, value in report.items()
        if isinstance(key, str) and key not in _REVIEWER_REPORT_UNSIGNED_KEYS
    }
    try:
        encoded = json.dumps(
            body, sort_keys=True, separators=(",", ":"), ensure_ascii=False
        ).encode("utf-8")
    except (TypeError, ValueError):
        return ""
    return hashlib.sha256(encoded).hexdigest()


def _report_provider(report: Mapping[str, Any]) -> str:
    provider = report.get("provider")
    return provider.strip()[:200] if isinstance(provider, str) else ""


def receipt_candidate_key(receipt: Any) -> str:
    """``task_id:request_id`` of the candidate a reviewer receipt was sealed for.

    ``""`` when the receipt's target is unreadable: no key, never a match.
    """

    target = receipt.get("target") if isinstance(receipt, Mapping) else None
    if not isinstance(target, Mapping):
        return ""
    task_id = str(target.get("task_id") or "")
    request_id = str(target.get("request_id") or "")
    if not task_id or not request_id:
        return ""
    return f"{task_id}:{request_id}"


def sealed_reviewer_report(card: Any) -> tuple[str, Mapping[str, Any]] | None:
    """``(candidate_key, report)`` from a reviewer card's sealed receipt, or None.

    The candidate key is the receipt target's ``task_id:request_id`` -- the
    exact candidate the hub sealed that report against. Anything unreadable is
    None (no evidence), never a match.
    """

    if not isinstance(card, Mapping):
        return None
    terminal = card.get("terminal_review")
    evidence = terminal.get("evidence") if isinstance(terminal, Mapping) else None
    receipt = (
        evidence.get("quality_review_receipt") if isinstance(evidence, Mapping) else None
    )
    if not isinstance(receipt, Mapping):
        return None
    report = receipt.get("report")
    candidate_key = receipt_candidate_key(receipt)
    if not isinstance(report, Mapping) or not candidate_key:
        return None
    return candidate_key, report


#: Card / terminal-review timestamps that order sealed reviewer reports.
_SEALED_REPORT_TIME_KEYS = ("updated_at", "reviewed_at", "claimed_at", "created_at")


def _timestamp_seconds(raw: Any) -> float | None:
    from datetime import datetime, timezone

    if isinstance(raw, (int, float)) and not isinstance(raw, bool):
        return float(raw)
    text = str(raw or "").strip()
    if not text:
        return None
    try:
        stamp = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=timezone.utc)
    return stamp.timestamp()


def sealed_report_time(card: Any) -> float | None:
    """Newest recorded timestamp of a sealed reviewer card, or None if unreadable."""

    if not isinstance(card, Mapping):
        return None
    terminal = card.get("terminal_review")
    newest: float | None = None
    for source in (card, terminal if isinstance(terminal, Mapping) else {}):
        for key in _SEALED_REPORT_TIME_KEYS:
            value = _timestamp_seconds(source.get(key))
            if value is not None and (newest is None or value > newest):
                newest = value
    return newest


def other_candidate_report_digests(
    sealed: Iterable[Any],
    *,
    current_candidates: Iterable[str],
    candidate_changed_path_hashes: Mapping[str, Any] | None = None,
) -> dict[str, frozenset[str]]:
    """provider -> body digests that provider sealed for OTHER candidates.

    ``sealed`` is reviewer cards from the task store, ``(candidate_key,
    report)`` pairs (:func:`sealed_reviewer_report`) or ``(candidate_key,
    report, sealed_time)`` triples. ``current_candidates`` are the keys that
    name THIS candidate -- the target and any identical-bytes predecessor whose
    reports are carried -- so a carried report is never compared against
    itself. NF-2026-02665: ``candidate_changed_path_hashes`` are THIS
    candidate's sealed bytes; a sealed report whose ``inspected_files`` are
    bound to exactly those bytes (:func:`inspected_hashes_match_candidate`)
    was written for the same candidate -- a validation-only replay keeps the
    bytes under a new request -- and is never "other". ``None`` keeps the
    request-identity rule alone, and a report over DIFFERENT bytes stays other.
    Bounded by :data:`MAX_PRIOR_REVIEWER_REPORT_DIGESTS` per provider,
    keeping the MOST RECENT digests: rows are ordered newest first by sealed
    time (:func:`sealed_report_time`; an unreadable time sorts last) before the
    cap, so a flood of old reports can never push a fresh constant one out.
    No I/O.
    """

    current = frozenset(str(key) for key in current_candidates if key)
    rows: list[tuple[float, int, str, str]] = []
    for index, item in enumerate(sealed):
        if isinstance(item, tuple):
            if len(item) not in (2, 3):
                continue
            candidate_key, report = item[0], item[1]
            sealed_time = _timestamp_seconds(item[2]) if len(item) == 3 else None
        else:
            pair = sealed_reviewer_report(item)
            if pair is None:
                continue
            candidate_key, report = pair
            sealed_time = sealed_report_time(item)
        if not isinstance(report, Mapping) or not candidate_key or candidate_key in current:
            continue
        # Same bytes only when the inspected rows ARE this candidate's
        # mapping: every hash equal (the predicate) and every path covered,
        # so a partial list over different bytes stays other.
        # NF-2026-03001: a deletion marker (sha256 null) binds no bytes, so it
        # is not part of the covered set.
        if inspected_hashes_match_candidate(
            report, candidate_changed_path_hashes
        ) and {
            row.get("path")
            for row in report[REVIEWER_INSPECTED_FILES_KEY]
            if row.get("sha256") is not None
        } == {
            path for path, sealed in candidate_changed_path_hashes.items() if sealed is not None
        }:
            continue
        provider = _report_provider(report)
        digest = reviewer_report_body_digest(report)
        if not provider or not digest:
            continue
        order = -sealed_time if sealed_time is not None else float("inf")
        rows.append((order, index, provider, digest))
    rows.sort(key=lambda row: (row[0], row[1]))
    digests: dict[str, set[str]] = {}
    for _order, _index, provider, digest in rows:
        bucket = digests.setdefault(provider, set())
        if len(bucket) < MAX_PRIOR_REVIEWER_REPORT_DIGESTS:
            bucket.add(digest)
    return {provider: frozenset(values) for provider, values in digests.items()}


#: Bound on the distinct reviewer providers one store scan filters for.
MAX_STORE_DIGEST_PROVIDERS = 32


def store_other_candidate_report_digests(
    repo: Any,
    *,
    current_candidates: Iterable[str],
    providers: Iterable[str],
    candidate_changed_path_hashes: Mapping[str, Any] | None = None,
) -> dict[str, frozenset[str]]:
    """:func:`other_candidate_report_digests` over the task store's sealed reviewer cards.

    Reads only ``quality_review`` cards whose reports name one of
    ``providers`` (the providers of the reports being judged). Read-only, and
    fail closed toward the caller's contract: any store failure returns ``{}``
    -- an explicit empty mapping, never None -- and the returned value only
    ever ADDS a blind reason.
    """

    wanted = frozenset(
        provider
        for provider in (str(value or "").strip()[:200] for value in providers)
        if provider
    )
    if not wanted:
        return {}
    literals = sorted(wanted)
    from . import task_store

    try:
        _readiness, db_path = task_store._require_ready(repo)
        conn = task_store._connect(db_path, readonly=True)
    except Exception:  # noqa: BLE001 -- an unreadable store contributes no digests
        return {}
    sql = "SELECT card_json FROM tasks WHERE topic='quality_review'"
    params: tuple[str, ...] = ()
    # Over the provider cap the prefilter would drop providers, so scan all.
    if len(literals) <= MAX_STORE_DIGEST_PROVIDERS and all(
        ch.isascii() and (ch.isalnum() or ch in "_.:-")
        for literal in literals
        for ch in literal
    ):
        # A card whose raw text lacks every wanted provider literal cannot
        # carry a report from one of them, so SQL drops it.
        sql += " AND (" + " OR ".join("instr(card_json, ?) > 0" for _ in literals) + ")"
        params = tuple(literals)
    sealed: list[tuple[str, Mapping[str, Any], float | None]] = []
    try:
        cursor = conn.execute(sql, params)
        while True:
            row = cursor.fetchone()
            if row is None:
                break
            try:
                card = json.loads(row[0] or "{}")
            except (TypeError, ValueError):
                continue
            pair = sealed_reviewer_report(card)
            if pair is None or _report_provider(pair[1]) not in wanted:
                continue
            sealed.append((pair[0], pair[1], sealed_report_time(card)))
    except Exception:  # noqa: BLE001 -- a failed read contributes no digests
        return {}
    finally:
        try:
            conn.close()
        except Exception:  # noqa: BLE001
            pass
    return other_candidate_report_digests(
        sealed,
        current_candidates=current_candidates,
        candidate_changed_path_hashes=candidate_changed_path_hashes,
    )


#: Reviewer-written report content besides ``findings`` that asserts the
#: candidate was read and therefore needs candidate-bound ``inspected_files``.
_REVIEWER_REPORT_CONTENT_KEYS = ("observations",)


def reviewer_report_unbound_to_candidate(
    report: Any, changed_path_hashes: Mapping[str, Any] | None
) -> bool:
    """NF-2026-01056: ``report`` is not bound to the candidate's sealed bytes.

    * A report that carries ``inspected_files`` must equal the candidate's
      ``changed_path_hashes`` (:func:`inspected_hashes_match_candidate`); a
      contradicting list is unbound whatever else the report says.
    * A report that carries findings or observations, or no ``findings`` list
      at all, and no ``inspected_files`` is unbound: absent evidence is not a
      pass, and asserting content does not prove the candidate was read.
    * A report with an EMPTY findings list, no observations and no
      ``inspected_files`` is not judged here: the hub's measured candidate read
      decides it (:func:`empty_findings_report_unbound`, surfaced to the gate
      as ``overlay_unreachable_reviewers``), so that rule stays single-sourced.

    A non-mapping report is unbound. No I/O.
    """

    if not isinstance(report, Mapping):
        return True
    if REVIEWER_INSPECTED_FILES_KEY in report:
        # NF-2026-01068: a list that names only PART of the candidate is not
        # the candidate's list -- the paths it leaves out were never read.
        return not inspected_report_hashes_bound(report, changed_path_hashes)
    findings = report.get("findings")
    if not isinstance(findings, list) or findings:
        return True
    return any(report.get(key) for key in _REVIEWER_REPORT_CONTENT_KEYS)


def _inspected_candidate_paths(
    report: Any, changed_path_hashes: Mapping[str, Any]
) -> set[str]:
    """The candidate paths ``report``'s ``inspected_files`` bind with an equal hash.

    NF-2026-03032: the card seals a deleted path as ``None``.  It has no bytes
    to read, so no row can be missing for it.
    """

    rows = report.get(REVIEWER_INSPECTED_FILES_KEY) if isinstance(report, Mapping) else None
    if not isinstance(rows, list) or len(rows) > MAX_REVIEWER_INSPECTED_FILES:
        return set()
    covered: set[str] = {path for path, sealed in changed_path_hashes.items() if sealed is None}
    for row in rows:
        if not isinstance(row, Mapping):
            continue
        path = row.get("path")
        digest = row.get("sha256")
        expected = changed_path_hashes.get(path) if isinstance(path, str) else None
        if isinstance(expected, str) and isinstance(digest, str) and digest == expected:
            covered.add(path)
    return covered


def reviewer_report_missing_paths(
    report: Any, changed_path_hashes: Mapping[str, Any] | None
) -> tuple[str, ...]:
    """NF-2026-01068: the sealed candidate paths ``report`` never bound, sorted.

    A path counts as inspected only when an ``inspected_files`` row names it
    with the candidate's own hash. With no candidate hashes there is nothing to
    measure against, so nothing is named (the binding rule is then not applied
    at all). No I/O.
    """

    if not isinstance(changed_path_hashes, Mapping) or not changed_path_hashes:
        return ()
    covered = _inspected_candidate_paths(report, changed_path_hashes)
    return tuple(sorted(str(path) for path in changed_path_hashes if path not in covered))


def blind_lens_missing_paths(
    reports: Iterable[Any],
    candidate_changed_path_hashes: Mapping[str, Any] | None,
) -> dict[str, tuple[str, ...]]:
    """Per judgment lens, the candidate paths NO report of that lens bound.

    The companion of :func:`blind_reviewer_lens_reasons` every surface names a
    blind lens's ``missing_paths`` with, so the packet, the accept preview, the
    accept and the reviewer automation list the same paths. Lenses whose
    reports together cover the candidate are absent. No I/O.
    """

    if (
        not isinstance(candidate_changed_path_hashes, Mapping)
        or not candidate_changed_path_hashes
    ):
        return {}
    covered: dict[str, set[str]] = {}
    for report in reports:
        if not isinstance(report, Mapping):
            continue
        lens = report.get("lens")
        if not isinstance(lens, str) or lens not in JUDGMENT_LENSES:
            continue
        covered.setdefault(lens, set()).update(
            _inspected_candidate_paths(report, candidate_changed_path_hashes)
        )
    missing: dict[str, tuple[str, ...]] = {}
    for lens, paths in covered.items():
        left = tuple(
            sorted(
                str(path)
                for path in candidate_changed_path_hashes
                if path not in paths
            )
        )
        if left:
            missing[lens] = left
    return missing


def reviewer_report_blind_reasons(
    report: Mapping[str, Any],
    *,
    disposed_finding_ids: frozenset[str] = frozenset(),
    overlay_unreachable_reviewers: frozenset[str] = frozenset(),
    candidate_changed_path_hashes: Mapping[str, Any] | None = None,
    other_candidate_digests: Mapping[str, Iterable[str]] | None = None,
    corrected_gate_check_ids: frozenset[str] = frozenset(),
) -> tuple[str, ...]:
    """Every reason ``report`` cannot be the report that clears its lens.

    * :data:`REVIEWER_BLIND_COULD_NOT_INSPECT` --
      :func:`reviewer_report_could_not_inspect`.
    * :data:`REVIEWER_BLIND_UNBOUND_TO_CANDIDATE` (NF-2026-01056) -- when the
      caller supplies the candidate's ``changed_path_hashes``,
      :func:`reviewer_report_unbound_to_candidate`: a report carrying findings
      or observations without matching ``inspected_files``, or with any
      contradicting list, is blind. Its findings still count as findings in
      the fold; it just cannot clear the lens.
    * :data:`REVIEWER_BLIND_CONSTANT_ACROSS_CANDIDATES` (NF-2026-01056) -- the
      report's body digest equals one the same provider sealed for a different
      candidate (:func:`other_candidate_report_digests`).

    ``None`` for either new input keeps exactly the pre-NF-2026-01056 rule.
    An empty tuple means the report is sighted. No I/O.
    """

    reasons: list[str] = []
    # NF-2026-01189: a report whose EVERY finding is a process_limit one citing
    # a gate check a validated correction turned green is judged without those
    # findings by the could-not-inspect branch only. The binding and constant
    # rules keep the ORIGINAL report: the check explains neither of them.
    judged = (
        {**report, "findings": []}
        if report_correction_cleared_checks(report, corrected_gate_check_ids)
        else report
    )
    branch = reviewer_report_blind_branch(
        judged,
        disposed_finding_ids=disposed_finding_ids,
        overlay_unreachable_reviewers=overlay_unreachable_reviewers,
        candidate_changed_path_hashes=candidate_changed_path_hashes,
    )
    if branch is not None:
        reasons.append(REVIEWER_BLIND_COULD_NOT_INSPECT)
        reasons.append(f"{REVIEWER_BLIND_COULD_NOT_INSPECT}:{branch}")
    if candidate_changed_path_hashes is not None and reviewer_report_unbound_to_candidate(
        report, candidate_changed_path_hashes
    ):
        reasons.append(REVIEWER_BLIND_UNBOUND_TO_CANDIDATE)
    # A content-free clean report (empty findings, no observations, no
    # inspected_files) is byte-identical by construction; the hub's measured
    # candidate read decides it, so the constant rule never judges it.
    content_free = (
        isinstance(report, Mapping)
        and REVIEWER_INSPECTED_FILES_KEY not in report
        and report.get("findings") == []
        and not any(report.get(key) for key in _REVIEWER_REPORT_CONTENT_KEYS)
    )
    if other_candidate_digests and not content_free:
        provider = _report_provider(report)
        prior = other_candidate_digests.get(provider) if provider else None
        digest = reviewer_report_body_digest(report)
        if prior and digest and digest in frozenset(prior):
            reasons.append(REVIEWER_BLIND_CONSTANT_ACROSS_CANDIDATES)
    return tuple(reasons)


def blind_reviewer_lens_reasons(
    reports: Iterable[Any],
    *,
    dismissed_by_finding: Mapping[str, str] | None = None,
    overlay_unreachable_reviewers: frozenset[str] = frozenset(),
    candidate_changed_path_hashes: Mapping[str, Any] | None = None,
    other_candidate_digests: Mapping[str, Iterable[str]] | None = None,
    corrected_gate_check_ids: frozenset[str] = frozenset(),
) -> dict[str, tuple[str, ...]]:
    """:func:`blind_reviewer_lenses`, with each blind lens's sorted reasons."""

    materialized = [
        report
        for report in reports
        if isinstance(report, Mapping)
        and isinstance(report.get("lens"), str)
        and report.get("lens") in JUDGMENT_LENSES
    ]
    dismissed = dismissed_by_finding or {}
    finding_id_counts: dict[str, int] = {}
    if dismissed:
        for report in materialized:
            report_findings = report.get("findings")
            for finding in report_findings if isinstance(report_findings, list) else ():
                if isinstance(finding, Mapping) and isinstance(finding.get("id"), str):
                    counted = f"reviewer:{report['lens']}:{finding['id'][:200]}"
                    finding_id_counts[counted] = finding_id_counts.get(counted, 0) + 1
    blind: dict[str, set[str]] = {}
    sighted: set[str] = set()
    for report in materialized:
        lens = report["lens"]
        disposed: frozenset[str] = frozenset()
        findings = report.get("findings")
        if dismissed and lens in {LENS_CORRECTNESS, LENS_SECURITY} and isinstance(
            findings, list
        ):
            disposed = frozenset(
                counted
                for counted in (
                    f"reviewer:{lens}:{finding['id'][:200]}"
                    for finding in findings
                    if isinstance(finding, Mapping)
                    and finding.get("disposition") == FINDING_DISPOSITION_PROCESS_LIMIT
                    and isinstance(finding.get("id"), str)
                    and isinstance(finding.get("severity"), str)
                    and finding["severity"] not in BLOCKING_SEVERITIES
                )
                if dismissal_lifts_finding(
                    counted,
                    severity=SEVERITY_LOW,
                    finding_id_counts=finding_id_counts,
                    dismissed_by_finding=dismissed,
                )
            )
        reasons = reviewer_report_blind_reasons(
            report,
            disposed_finding_ids=disposed,
            overlay_unreachable_reviewers=overlay_unreachable_reviewers,
            candidate_changed_path_hashes=candidate_changed_path_hashes,
            other_candidate_digests=other_candidate_digests,
            corrected_gate_check_ids=corrected_gate_check_ids,
        )
        if reasons:
            blind.setdefault(lens, set()).update(reasons)
        else:
            sighted.add(lens)
    return {
        lens: tuple(sorted(reasons))
        for lens, reasons in blind.items()
        if lens not in sighted
    }


def blind_reviewer_lenses(
    reports: Iterable[Any],
    *,
    dismissed_by_finding: Mapping[str, str] | None = None,
    overlay_unreachable_reviewers: frozenset[str] = frozenset(),
    candidate_changed_path_hashes: Mapping[str, Any] | None = None,
    other_candidate_digests: Mapping[str, Iterable[str]] | None = None,
) -> set[str]:
    """The judgment lenses NOTHING inspected, from raw reviewer reports.

    A LENS is blind when every report for it is blind and none is sighted: one
    sighted read of the same packet answers a blind one, which is what lets a
    supplemental round -- or a fresh reviewer -- clear the lens at all.

    This is the ONE rule behind ``reviewer_could_not_inspect``, and it exists as
    a function so that the three places that must agree about it cannot drift:
    :func:`fold_quality_verdict` refuses acceptance with it, ``accept_preview``
    predicts that refusal with it, and
    :func:`review_orchestrator.existing_lens_reviewer` refuses to REUSE a
    reviewer it names (NF-2026-01158, via
    :func:`reviewer_card_lens_verdict_is_blind`).

    ``dismissed_by_finding`` (:func:`dismissed_finding_receipts` over
    dispositions the caller already bound to this candidate and reviewer
    receipt) lets a correctness/security ``process_limit`` finding that a
    manager dismissed stop counting toward blindness (NF-2026-01762). The
    lifting condition is :func:`dismissal_lifts_finding`, so the id must be
    unique across every report given and the severity non-blocking. A report
    with any ``process_limit`` finding left undisposed stays blind, and with
    no dispositions this is exactly the rule it was before they existed.

    NF-2026-01056: ``candidate_changed_path_hashes`` binds every report to the
    candidate (:func:`reviewer_report_unbound_to_candidate`: findings or
    observations without matching ``inspected_files``, or a contradicting list,
    is blind), and ``other_candidate_digests`` (:func:`other_candidate_report_digests`)
    blinds a report byte-identical to one the same provider sealed for another
    candidate. Per-report reasons are :func:`reviewer_report_blind_reasons`;
    :func:`blind_reviewer_lens_reasons` is this set with its reasons.

    Performs no I/O and trusts no model-supplied pass/fail field. Every
    disposition-free return value only ever ADDS a refusal.
    """

    return set(
        blind_reviewer_lens_reasons(
            reports,
            dismissed_by_finding=dismissed_by_finding,
            overlay_unreachable_reviewers=overlay_unreachable_reviewers,
            candidate_changed_path_hashes=candidate_changed_path_hashes,
            other_candidate_digests=other_candidate_digests,
        )
    )


def reviewer_card_lens_verdict_is_blind(card: Any, lens: str) -> bool:
    """True only when a reviewer card's OWN sealed report for ``lens`` is blind.

    The report is read from
    ``terminal_review.evidence.quality_review_receipt.report`` -- the receipt the
    server verified and sealed. There is deliberately no parameter through which
    a model, a worker or a manager could hand this function a report or a
    verdict: the card is the only input, and a caller that wants a different
    answer has to make a reviewer produce one.

    A card with no sealed report for this lens is UNKNOWN, never blind, so an
    unreadable or not-yet-finished reviewer behaves exactly as it did before.
    Blind is the only answer that changes anything, and all it can do is refuse
    a reuse -- buying MORE review, never less.
    """

    if not isinstance(card, Mapping) or not lens:
        return False
    terminal = card.get("terminal_review")
    evidence = terminal.get("evidence") if isinstance(terminal, Mapping) else None
    receipt = (
        evidence.get("quality_review_receipt")
        if isinstance(evidence, Mapping)
        else None
    )
    report = receipt.get("report") if isinstance(receipt, Mapping) else None
    if not isinstance(report, Mapping) or str(report.get("lens") or "") != lens:
        return False
    return lens in blind_reviewer_lenses((report,))


def _reviewer_model_for(report: Mapping[str, Any]) -> str:
    """Recover a reviewer's declared model from the raw report it describes.

    The rung is derived from the report ITSELF, never by searching the report
    list for the first ``(lens, provider)`` match: two reviewers for the same
    lens and provider on different models must resolve to their OWN models, not
    both to the first one found. The normalized report intentionally carries no
    ``model`` key (its shape is a fixed five-key contract), so the model is read
    straight from the raw report. Absent/non-string is a bounded ``""``, which
    resolves to the same_model rung against a same-model worker.
    """

    if not isinstance(report, Mapping):
        return ""
    model = report.get("model")
    return model.strip() if isinstance(model, str) else ""


def _best_independence_rung(
    *,
    worker_provider: str,
    worker_model: str,
    lens: str,
    reports: Sequence[Mapping[str, Any]],
    raw_reports: list[Mapping[str, Any]],
) -> dict[str, Any]:
    """Return the most independent rung any sighted reviewer for a lens reached.

    Independence is the recorded ladder resolved by
    :func:`quality_review.resolve_independence_rung`, never a vendor comparison.
    Each rung is derived from the RAW report it describes -- that report's own
    provider and its own model -- so a second reviewer for the same lens and
    provider on a different model is no longer invisible, and a same-model review
    can no longer be recorded at a cross-model rung. Only reports carrying the
    validated read-only reviewer shape and a non-empty string provider are
    counted. ``reports`` is non-empty by construction, so at least one matching
    raw report exists and a rung is always returned. When a lens has several
    reports the best (lowest ``rung_index``, i.e. most independent) rung is kept.
    """

    best: dict[str, Any] | None = None
    for report in raw_reports:
        if not isinstance(report, Mapping) or report.get("lens") != lens:
            continue
        if report.get("read_only") is not True or report.get("can_mutate_repo") is not False:
            continue
        provider = report.get("provider")
        if not isinstance(provider, str) or not provider.strip():
            continue
        record = quality_review.resolve_independence_rung(
            worker_provider=worker_provider,
            reviewer_provider=provider.strip(),
            worker_model=worker_model,
            reviewer_model=_reviewer_model_for(report),
        )
        if best is None or record["rung_index"] < best["rung_index"]:
            best = record
    # A normalized report for this lens implies a matching raw one, so the
    # loop always found at least one report and ``best`` is set.
    assert reports and best is not None
    return best


def _finding_receipts_for(
    finding_dispositions: Iterable[Mapping[str, Any]] | None, disposition: str
) -> dict[str, str]:
    """Finding id -> disposition receipt digest for every ``disposition`` row."""
    receipts: dict[str, str] = {}
    for row in finding_dispositions or ():
        if not isinstance(row, Mapping):
            continue
        if str(row.get("disposition") or "") != disposition:
            continue
        finding_id = str(row.get("finding_id") or "")
        if finding_id:
            receipts[finding_id] = str(row.get("receipt_sha256") or "")
    return receipts


def dismissed_finding_receipts(
    finding_dispositions: Iterable[Mapping[str, Any]] | None,
) -> dict[str, str]:
    """Finding id -> disposition receipt digest for every ``dismissed`` row."""
    return _finding_receipts_for(finding_dispositions, "dismissed")


def debt_finding_receipts(
    finding_dispositions: Iterable[Mapping[str, Any]] | None,
) -> dict[str, str]:
    """Finding id -> disposition receipt digest for every ``debt`` row."""
    return _finding_receipts_for(finding_dispositions, "debt")


def dismissal_lifts_finding(
    finding_id: str,
    *,
    severity: str,
    finding_id_counts: Mapping[str, int],
    dismissed_by_finding: Mapping[str, str],
) -> bool:
    """THE rule for whether a manager dismissal lifts one finding (NF-2026-01170).

    True only when the finding id occurs exactly once across every report the
    caller counted, a bound ``dismissed`` row names it, and its severity is not
    in ``NON_DISMISSABLE_SEVERITIES`` (a HIGH finding is liftable only because
    the dismissal receipt had to cite the contract, NF-2026-01838).
    ``fold_quality_verdict`` and ``accept_preview`` both call this, so the
    preview can never drop a blocker the verdict keeps. The caller still owns
    the lens and actionable conditions of the blocker itself.
    """
    return (
        severity not in NON_DISMISSABLE_SEVERITIES
        and finding_id in dismissed_by_finding
        and finding_id_counts.get(finding_id) == 1
    )


def debt_lifts_finding(
    finding_id: str,
    *,
    severity: str,
    finding_id_counts: Mapping[str, int],
    debt_by_finding: Mapping[str, str],
) -> bool:
    """THE rule for whether a ``debt`` row lifts one finding (NF-2026-02834).

    Only a LOW finding, never any higher severity, and only an id that occurs
    exactly once across the counted reports. ``fold_quality_verdict`` and
    ``accept_preview`` both call this, and only while the canonical
    repository's policy is on (:func:`low_debt_policy_refusal`).
    """
    return (
        severity == SEVERITY_LOW
        and finding_id in debt_by_finding
        and finding_id_counts.get(finding_id) == 1
    )


def finding_blocker_liftable(lens: str, severity: str) -> bool:
    """THE lens rule for which actionable finding a manager may lift (NF-2026-01138).

    Every correctness/security finding is a refinement blocker, and any
    judgment-lens finding at a ``BLOCKING_SEVERITIES`` level blocks accept too,
    so each of those may be lifted by a bound dismissal or a validated manager
    correction. ``fold_quality_verdict``, ``accept_preview`` and
    ``dispose_review_finding`` all call this, so a finding that can block
    accept can always be disposed. CRITICAL stays never-liftable through
    :func:`dismissal_lifts_finding` and each caller's own
    ``NON_DISMISSABLE_SEVERITIES`` gate; a non-blocking code_quality finding
    is still not a blocker and is not liftable.
    """
    return lens in {LENS_CORRECTNESS, LENS_SECURITY} or (
        lens in JUDGMENT_LENSES and severity in BLOCKING_SEVERITIES
    )


def fold_quality_verdict(
    checks: Iterable[EvidenceCheck | Mapping[str, Any]],
    *,
    risk_profile: Mapping[str, Any] | None = None,
    reviewer_reports: Iterable[Mapping[str, Any]] = (),
    combined_tree_checks: Iterable[EvidenceCheck | Mapping[str, Any]] = (),
    worker_provider: str = "",
    worker_model: str = "",
    human_approval: bool = False,
    config_error: str = "",
    replay_binding: Mapping[str, Any] | None = None,
    review_packets: Mapping[str, Mapping[str, Any]] | None = None,
    supplemental_rounds: Mapping[str, int] | None = None,
    finding_dispositions: Iterable[Mapping[str, Any]] | None = None,
    corrected_finding_ids: Iterable[str] = (),
    corrected_gate_check_ids: Iterable[str] = (),
    overlay_unreachable_reviewers: frozenset[str] = frozenset(),
    candidate_changed_path_hashes: Mapping[str, Any] | None = None,
    other_candidate_digests: Mapping[str, Iterable[str]] | None = None,
    debt_lifts_low: bool = False,
) -> dict[str, Any]:
    """Purely fold mechanical and reviewer evidence into one final verdict.

    The function performs no I/O and trusts no model-supplied pass/fail field.
    Blocking mechanical states, malformed reviewer evidence, missing required
    lenses and required combined-tree failures all produce ``unverified``.

    ``finding_dispositions`` (NF-2026-01170) are manager disposition receipts
    the CALLER already bound to this exact candidate and reviewer receipt. A
    ``dismissed`` row lifts only that finding's ``refinement_required`` blocker
    and is recorded as a manager-dismissed reviewer false positive; any other
    disposition, and any finding at a blocking severity, changes nothing. With
    no dispositions the verdict is exactly what it was before they existed.

    ``debt_lifts_low`` (NF-2026-02834) is the canonical repository's policy,
    resolved by the caller with :func:`low_debt_policy_refusal`. Only then does
    a ``debt`` row lift a LOW finding; with it off, such a row changes nothing.

    ``corrected_gate_check_ids`` (NF-2026-01189) names gate checks a VALIDATED
    manager correction repaired (:func:`correction_gate_check_ids`). Each is
    intersected here with this run's own PASSED ``checks``; a report whose every
    finding is a ``process_limit`` one citing such a check is read without those
    findings (:func:`reviewer_report_blind_reasons`). Every other blind reason
    stays, and with the default empty set the fold is unchanged.
    """

    dismissed_by_finding = dismissed_finding_receipts(finding_dispositions)
    manager_dismissed: list[dict[str, Any]] = []
    corrected_ids = frozenset(str(value) for value in corrected_finding_ids)
    corrected_gate_ids = frozenset(
        value for value in corrected_gate_check_ids if isinstance(value, str) and value
    )
    manager_corrected: list[dict[str, Any]] = []
    debt_by_finding = debt_finding_receipts(finding_dispositions) if debt_lifts_low else {}
    manager_debt: list[dict[str, Any]] = []

    profile = dict(risk_profile or resolve_risk_profile())
    effective_tier = profile.get("effective_tier")
    if effective_tier not in _RISK_RANK:
        raise MalformedConfigError("risk profile effective_tier invalid")
    required_lenses = tuple(profile.get("required_reviewer_lenses") or ())
    if any(lens not in JUDGMENT_LENSES for lens in required_lenses):
        raise MalformedConfigError("risk profile contains invalid reviewer lens")

    lens_rows: dict[str, dict[str, Any]] = {
        lens: {
            "lens": lens,
            "status": STATUS_SKIPPED,
            "evidence_ids": [],
            "finding_ids": [],
            "observation_ids": [],
        }
        for lens in QUALITY_LENSES
    }
    blockers: list[str] = []
    normalized_checks: list[dict[str, Any]] = []
    try:
        normalized_checks = [_check_payload(check) for check in checks]
    except MalformedConfigError as exc:
        blockers.append("mechanical_schema:" + str(exc)[:300])
    for check in normalized_checks:
        check_id = str(check["check_id"])
        status = str(check["status"])
        lenses = _CHECK_KIND_LENSES.get(str(check["kind"]), (LENS_CODE_QUALITY,))
        for lens in lenses:
            row = lens_rows[lens]
            row["evidence_ids"].append(check_id)
            if status in {STATUS_FAILED, STATUS_NOT_AVAILABLE}:
                row["status"] = status
            elif status == STATUS_PASSED and row["status"] == STATUS_SKIPPED:
                row["status"] = STATUS_PASSED
        if status in {STATUS_FAILED, STATUS_NOT_AVAILABLE}:
            blockers.append(check_id)

    raw_reports = list(reviewer_reports)
    # HASH-KEYED REPLAY, ADMITTED ONLY ON BOTH HASHES.
    #
    # A report may be a REPLAY: an earlier reviewer's authenticated report on a
    # byte-identical candidate under an identical contract, carried forward
    # instead of paying for the same judgment twice. It counts for its lens --
    # and so answers ``required_reviewer_missing`` -- only when BOTH the
    # candidate digest and the contract identity of the report match this
    # target's, and both are present.
    #
    # This can only ever make acceptance stricter. A replay whose binding does
    # not match is not silently ignored: it is dropped from the evidence AND
    # named as a blocker, so a mismatched replay refuses acceptance rather than
    # quietly leaving a lens uncovered. Nothing here can turn a missing lens
    # into a present one on anything weaker than an exact double match.
    replay_rejected: list[str] = []
    if raw_reports:
        expected_candidate = str((replay_binding or {}).get("candidate_sha256") or "")
        expected_contract = str(
            (replay_binding or {}).get("contract_identity_sha256") or ""
        )
        admitted: list[Mapping[str, Any]] = []
        for report in raw_reports:
            replay = report.get("replay") if isinstance(report, Mapping) else None
            if not isinstance(replay, Mapping):
                admitted.append(report)
                continue
            observed_candidate = str(replay.get("candidate_sha256") or "")
            observed_contract = str(replay.get("contract_identity_sha256") or "")
            if (
                expected_candidate
                and expected_contract
                and observed_candidate == expected_candidate
                and observed_contract == expected_contract
            ):
                admitted.append(report)
                continue
            lens_name = report.get("lens") if isinstance(report, Mapping) else None
            replay_rejected.append(
                "replayed_reviewer_binding_mismatch:"
                + (str(lens_name) if lens_name in JUDGMENT_LENSES else "unknown_lens")
            )
        raw_reports = admitted
    blockers.extend(sorted(set(replay_rejected)))
    normalized_reports, schema_errors = normalize_reviewer_reports(raw_reports)
    blockers.extend(schema_errors)

    # Blindness is a property of the REPORT, not of the tier, and it is resolved
    # up front for EVERY judgment lens so that both the skipped->passed lift
    # below and the tier-wide blindness sweep after it can honour it. Before
    # NF-2026-00344 it was consumed only inside the required-lenses loop, so a
    # blind reviewer for a lens the tier did not require (security/code_quality
    # at medium) was never checked and its report's mere existence lifted the
    # lens to passed.
    #
    # A LENS is blind when NOTHING inspected it. That is the exact claim
    # ``reviewer_could_not_inspect`` makes, and stating it per LENS rather than
    # per REPORT is what makes a second read able to answer it: a lens can carry
    # a blind first read and a sighted second one, and the second is a real
    # attributable review of these exact bytes.
    #
    # This cannot weaken the gate. A lens whose every report is blind is still
    # blind, still never PASSED, and still blocks; a blind report still
    # satisfies nothing by existing. The single-report case -- every dispatch
    # before supplemental rounds existed -- is bit-for-bit unchanged. What it
    # refuses to do is let one blind reviewer permanently veto a lens that was
    # afterwards actually read, which would make the re-read pointless and
    # leave the chain with no exit but a rerun of the untouched candidate.
    #
    # The rule itself lives in :func:`blind_reviewer_lenses`, stated once:
    # ``accept_preview`` predicts this fold's refusal with that same function,
    # and reviewer REUSE is refused with it too (NF-2026-01158), so the preview,
    # the acceptance and the decision to buy a fresh reviewer cannot disagree
    # about which lens nothing inspected.
    # NF-2026-01189: "turned green" is MEASURED here, never claimed by the
    # caller. Only a caller-named check that is in this run's own ``checks`` and
    # PASSED on every row carrying its id can clear a ``process_limit`` finding.
    green_corrected_checks = frozenset(
        check_id
        for check_id in corrected_gate_ids
        if (
            statuses := [
                str(check["status"])
                for check in normalized_checks
                if str(check["check_id"]) == check_id
            ]
        )
        and all(status == STATUS_PASSED for status in statuses)
    )
    blind_lens_reasons = blind_reviewer_lens_reasons(
        raw_reports,
        dismissed_by_finding=dismissed_by_finding,
        overlay_unreachable_reviewers=overlay_unreachable_reviewers,
        candidate_changed_path_hashes=candidate_changed_path_hashes,
        other_candidate_digests=other_candidate_digests,
        corrected_gate_check_ids=green_corrected_checks,
    )
    blind_lenses: set[str] = set(blind_lens_reasons)

    reports_by_lens: dict[str, list[dict[str, Any]]] = {}
    refine_required = False
    # A dismissal names a finding id, and two reports of one lens can reuse an
    # id: an id that is not unique across the reports is never suppressed.
    finding_id_counts: dict[str, int] = {}
    if dismissed_by_finding or corrected_ids or debt_by_finding:
        for report in normalized_reports:
            for finding in report["findings"]:
                counted_id = f"reviewer:{report['lens']}:{finding['id']}"
                finding_id_counts[counted_id] = finding_id_counts.get(counted_id, 0) + 1
    for report in normalized_reports:
        lens = str(report["lens"])
        reports_by_lens.setdefault(lens, []).append(report)
        row = lens_rows[lens]
        # A report's mere EXISTENCE no longer lifts a lens from skipped to
        # passed: only a report from a reviewer that actually observed the
        # packet does. A blind reviewer leaves the lens skipped here and is
        # marked reviewer_could_not_inspect by the sweep below.
        if row["status"] == STATUS_SKIPPED and lens not in blind_lenses:
            row["status"] = STATUS_PASSED
        for finding in report["findings"]:
            finding_id = f"reviewer:{lens}:{finding['id']}"
            if finding["actionable"] is not True:
                row["observation_ids"].append(finding_id)
                continue
            row["finding_ids"].append(finding_id)
            # NF-2026-01138: one rule names which finding may be lifted, the
            # same rule dispose_review_finding and accept_preview use, so every
            # finding that blocks accept here can be disposed there.
            liftable = finding_blocker_liftable(lens, str(finding["severity"]))
            dismissal_lifted = liftable and dismissal_lifts_finding(
                finding_id,
                severity=str(finding["severity"]),
                finding_id_counts=finding_id_counts,
                dismissed_by_finding=dismissed_by_finding,
            )
            # A confirmed HIGH finding the manager repaired through a validated
            # manager_correction (NF-2026-01105) is lifted like a dismissal:
            # only on a liftable finding, only for a finding id that is unique
            # across these reports, and never at CRITICAL.
            correction_lifted = (
                liftable
                and finding_id in corrected_ids
                and finding["severity"] not in NON_DISMISSABLE_SEVERITIES
                and finding_id_counts.get(finding_id) == 1
            )
            if (
                finding["severity"] in BLOCKING_SEVERITIES
                and not dismissal_lifted
                and not correction_lifted
            ):
                blockers.append(finding_id)
                row["status"] = STATUS_FAILED
            if dismissal_lifted:
                # A manager-dismissed finding: only THIS finding is lifted,
                # on the record. A HIGH one is lifted only by a
                # contract-citing, manager-signed dismissal
                # (NF-2026-01838); CRITICAL never reaches this branch.
                contract_dismissal = finding["severity"] in BLOCKING_SEVERITIES
                manager_dismissed.append(
                    {
                        "finding_id": finding_id,
                        "lens": lens,
                        "severity": str(finding["severity"]),
                        "disposition": "dismissed",
                        "classification": (
                            "manager_dismissed_contract_counter_evidence"
                            if contract_dismissal
                            else "manager_dismissed_reviewer_false_positive"
                        ),
                        "receipt_sha256": dismissed_by_finding[finding_id],
                        **({"manager_signed": True} if contract_dismissal else {}),
                    }
                )
                continue
            if correction_lifted:
                # A manager-corrected finding (NF-2026-01469): the fix was
                # already validated before this fold ran. A confirmed HIGH
                # is recorded here too (NF-2026-01105); a CRITICAL never
                # reaches this branch, and an id that is not unique across
                # these reports is never lifted.
                manager_corrected.append(
                    {
                        "finding_id": finding_id,
                        "lens": lens,
                        "severity": str(finding["severity"]),
                        "classification": "manager_corrected_finding",
                    }
                )
                continue
            if debt_lifts_low and debt_lifts_finding(
                finding_id,
                severity=str(finding["severity"]),
                finding_id_counts=finding_id_counts,
                debt_by_finding=debt_by_finding,
            ):
                # NF-2026-02834: a real LOW defect the manager keeps as debt.
                # The accept files one NeedFix per row recorded here, so a LOW
                # finding on a lens that never blocked is recorded as well.
                manager_debt.append(
                    {
                        "finding_id": finding_id,
                        "lens": lens,
                        "severity": str(finding["severity"]),
                        "disposition": "debt",
                        "classification": "manager_recorded_debt",
                        "receipt_sha256": debt_by_finding[finding_id],
                    }
                )
                continue
            if lens in {LENS_CORRECTNESS, LENS_SECURITY}:
                refine_required = True
                if finding["severity"] not in BLOCKING_SEVERITIES:
                    blockers.append(f"refinement_required:{finding_id}")
                    row["status"] = STATUS_FAILED

    # A reviewer that produced no observation is never PASSED, at any tier --
    # the skipped->passed lift above already refuses to promote a blind lens, so
    # it stays skipped here. Where the tier runs an attributable review (it
    # requires at least one lens), a dispatched-but-blind reviewer for ANY
    # judgment lens -- not only the tier's required ones -- is a blocking process
    # failure: reviewer_could_not_inspect, never passed. At a tier that requires
    # no review at all, an unsolicited blind review is non-blocking noise: it is
    # simply not counted (left skipped), still never passed. The required-lenses
    # loop below re-affirms the blocker for its own lenses (de-duplicated).
    review_active = bool(required_lenses)
    if review_active:
        for lens in sorted(blind_lenses):
            lens_rows[lens]["status"] = STATUS_REVIEWER_COULD_NOT_INSPECT
            blockers.append(f"reviewer_could_not_inspect:{lens}")
    # NF-2026-01056: name WHY a lens stays blind when it is a binding reason,
    # not only the reviewer's own could-not-inspect signal. Recorded only; the
    # blocker above (and every finding's own blocker) is unchanged.
    for lens, reasons in blind_lens_reasons.items():
        if set(reasons) - {REVIEWER_BLIND_COULD_NOT_INSPECT}:
            lens_rows[lens]["blind_reasons"] = list(reasons)
    # NF-2026-01189: NAME the gate checks a sighted lens was cleared by, so the
    # lift is on the record. Recorded only; nothing here adds or removes a blocker.
    for report in raw_reports:
        cleared_checks = report_correction_cleared_checks(report, green_corrected_checks)
        cleared_lens = report.get("lens") if isinstance(report, Mapping) else None
        if cleared_checks and isinstance(cleared_lens, str) and cleared_lens in lens_rows:
            if cleared_lens not in blind_lenses:
                named = lens_rows[cleared_lens].setdefault(
                    "correction_cleared_gate_checks", []
                )
                named.extend(check for check in cleared_checks if check not in named)
    # NF-2026-01068: and WHICH candidate paths nothing of that lens read.
    blind_missing = blind_lens_missing_paths(raw_reports, candidate_changed_path_hashes)
    for lens in blind_lenses:
        if blind_missing.get(lens):
            lens_rows[lens]["missing_paths"] = list(blind_missing[lens])

    # THE PLAN IS NOT A PARDON.
    #
    # Every blocker above stands exactly as written: a blind lens is
    # reviewer_could_not_inspect and this verdict is unverified. What follows
    # only NAMES the bounded remedy proportionate to that failure -- one more
    # read of the same sealed packet by the same lens -- so the caller that
    # can act on it does not have to re-derive it from prose, and so the
    # decision is made once, from the packet, rather than by whichever manager
    # happens to read the blockers.
    #
    # A lens with no sealed packet here gets no plan (``packet_evidence_missing``)
    # and therefore no round: missing evidence stays missing. Nothing in this
    # block appends to ``blockers``, removes from it, or touches ``lens_rows``.
    supplemental_inspection: list[dict[str, Any]] = []
    if review_active and blind_lenses:
        from . import quality_reviewer as _quality_reviewer

        packets = review_packets if isinstance(review_packets, Mapping) else {}
        rounds = supplemental_rounds if isinstance(supplemental_rounds, Mapping) else {}
        for lens in sorted(blind_lenses):
            completed = rounds.get(lens)
            supplemental_inspection.append(
                _quality_reviewer.plan_supplemental_inspection(
                    lens=lens,
                    packet=packets.get(lens),
                    completed_rounds=(
                        completed
                        if isinstance(completed, int)
                        and not isinstance(completed, bool)
                        else 0
                    ),
                )
            )

    # Independence is a recorded ladder, not a vendor check. The
    # ``cross_provider_required`` flag now only marks the tiers that *require* an
    # attributable independent review; it no longer gates acceptance by comparing
    # vendors. A same-provider (or single-provider, single-model) review is
    # accepted at the ``same_model_fresh_context`` rung -- what makes it
    # independent (the anti-anchored packet, the sealed candidate, the separate
    # read-only reviewer process and the authenticated packet_sha256-bound
    # submission) holds on every rung. The fold blocks only when no rung in the
    # ladder applies: an unattributable worker (missing ``worker_provider``) is
    # not a review, so it stays a blocker.
    independence_required = bool(profile.get("cross_provider_required"))
    independence_rungs: dict[str, dict[str, Any]] = {}
    for lens in required_lenses:
        reports = reports_by_lens.get(lens, [])
        if not reports:
            blocker = f"required_reviewer_missing:{lens}"
            blockers.append(blocker)
            lens_rows[lens]["status"] = STATUS_NOT_AVAILABLE
            continue
        if lens in blind_lenses:
            blockers.append(f"reviewer_could_not_inspect:{lens}")
            lens_rows[lens]["status"] = STATUS_REVIEWER_COULD_NOT_INSPECT
            continue
        if not independence_required:
            continue
        if not worker_provider:
            # No rung on the ladder applies to an unattributable worker.
            blockers.append(f"worker_provider_missing_for_independence:{lens}")
            lens_rows[lens]["status"] = STATUS_NOT_AVAILABLE
            continue
        rung_record = _best_independence_rung(
            worker_provider=worker_provider,
            worker_model=worker_model,
            lens=lens,
            reports=reports,
            raw_reports=raw_reports,
        )
        if rung_record["rung"] not in quality_review.INDEPENDENCE_LADDER:
            # Defensive: an unresolvable rung is never accepted silently.
            blockers.append(f"independence_rung_unresolved:{lens}")
            lens_rows[lens]["status"] = STATUS_NOT_AVAILABLE
            continue
        independence_rungs[lens] = rung_record
        lens_rows[lens]["independence_rung"] = rung_record["rung"]
        lens_rows[lens]["independence"] = rung_record

    combined_rows: list[dict[str, Any]] = []
    # NF-2026-00598: a blocking combined-tree check (declared invariants among
    # them) must carry its own diagnostics into the verdict, not only its id,
    # so an acceptance refusal names what failed and why.
    combined_failures: list[dict[str, Any]] = []
    combined_raw = list(combined_tree_checks)
    try:
        combined_rows = [_check_payload(check) for check in combined_raw]
    except MalformedConfigError as exc:
        blockers.append("combined_tree_schema:" + str(exc)[:300])
    if profile.get("combined_tree_required"):
        if not combined_rows:
            blockers.append("combined_tree_evidence_missing")
        else:
            for raw_check, row in zip(combined_raw, combined_rows):
                if row["status"] == STATUS_PASSED:
                    continue
                if row["status"] == STATUS_SKIPPED and _combined_tree_skip_exempt(
                    str(row.get("summary") or ""),
                    parent_tier=str(profile.get("effective_tier") or RISK_LOW),
                ):
                    continue
                blockers.append(f"combined_tree:{row['check_id']}")
                raw_error = (
                    raw_check.error
                    if isinstance(raw_check, EvidenceCheck)
                    else raw_check.get("error")
                )
                combined_failures.append({
                    "check_id": row["check_id"],
                    "kind": row["kind"],
                    "status": row["status"],
                    "summary": str(row.get("summary") or ""),
                    "error": str(raw_error or "")[:MAX_SUMMARY_CHARS],
                })

    if profile.get("explicit_human_approval_required") and not human_approval:
        blockers.append("explicit_human_approval_missing")

    if config_error:
        blockers.append("quality_config_error")
    unique_blockers = list(dict.fromkeys(blockers))
    return {
        "schema_id": VERDICT_SCHEMA_ID,
        "status": "verified" if not unique_blockers else "unverified",
        "passed": not unique_blockers,
        "risk_profile": profile,
        "lenses": [lens_rows[lens] for lens in QUALITY_LENSES],
        "mechanical_checks": normalized_checks,
        "reviewer_reports": normalized_reports,
        "combined_tree_checks": combined_rows,
        "combined_tree_failures": combined_failures,
        "blocking_evidence": unique_blockers,
        "refine_required": bool(refine_required),
        # The achieved independence rung per required lens, so an accepted card
        # records exactly how independent each review was.
        "independence_rungs": independence_rungs,
        # One bounded plan per blind lens, empty whenever nothing is blind.
        # Advisory to this verdict and load-bearing for its caller: it never
        # appears in ``blocking_evidence`` and never changes ``passed``.
        "supplemental_inspection": supplemental_inspection,
        "config_error": config_error[:MAX_SUMMARY_CHARS],
        # Present only when a manager dismissal actually lifted a blocker, so
        # a fold with no dispositions is byte-identical to before NF-2026-01170.
        **(
            {"manager_dismissed_findings": manager_dismissed}
            if manager_dismissed
            else {}
        ),
        # Present only when a manager correction actually lifted a blocker, so
        # a fold with no correction is byte-identical to before NF-2026-01469.
        **(
            {"manager_corrected_findings": manager_corrected}
            if manager_corrected
            else {}
        ),
        # Present only when the canonical policy let a LOW finding be debt
        # (NF-2026-02834), so a fold with the policy off is byte-identical.
        **({"manager_recorded_debt": manager_debt} if manager_debt else {}),
    }


def _exact_exists(repo_root: Path, relative: str) -> bool:
    candidate = repo_root / relative
    return candidate.is_file()


_DOTNET_ROOT_SUFFIXES = (".sln", ".slnx", ".csproj", ".fsproj", ".vbproj")


def _root_holds_dotnet_project(root: Path) -> bool:
    """True when the root directory itself holds a .NET project file.

    One non-recursive scandir of the root; nothing below it is read. An
    unreadable root means False.
    """

    try:
        with os.scandir(root) as entries:
            for entry in entries:
                if not entry.name.lower().endswith(_DOTNET_ROOT_SUFFIXES):
                    continue
                try:
                    if entry.is_file():
                        return True
                except OSError:
                    continue
    except OSError:
        return False
    return False


def detect_languages(repo_root: Path | str) -> dict[str, bool]:
    """Bounded exact-path detection of declared languages. No recursion."""

    root = Path(repo_root)
    languages = {
        lang: any(_exact_exists(root, rel) for rel in manifests)
        for lang, manifests in _LANGUAGE_MANIFESTS.items()
        if manifests
    }
    languages["dotnet"] = _root_holds_dotnet_project(root)
    return languages


_SUGGESTED_MANIFEST_MAX_BYTES = 1024 * 1024
_DART_FLUTTER_SDK_LINE = re.compile(
    r"^[ \t]*sdk:[ \t]*flutter[ \t]*(?:#[^\r\n]*)?\r?$", re.MULTILINE
)


def _read_small_manifest(root: Path, relative: str) -> str | None:
    """Manifest text read at most 1 MiB; None when absent, oversized or unreadable."""

    try:
        with (root / relative).open("rb") as handle:
            raw = handle.read(_SUGGESTED_MANIFEST_MAX_BYTES + 1)
        if len(raw) > _SUGGESTED_MANIFEST_MAX_BYTES:
            return None
        return raw.decode("utf-8")
    except (OSError, ValueError):
        return None


def _suggest_fixed(argv: Sequence[str], *required_any: str) -> Any:
    """Gate for a fixed argv, optionally needing one of the root files."""

    def gate(root: Path) -> list[str] | None:
        if required_any and not any(_exact_exists(root, rel) for rel in required_any):
            return None
        return list(argv)

    return gate


def _suggest_dart(root: Path) -> list[str] | None:
    text = _read_small_manifest(root, "pubspec.yaml")
    if text is None:
        return None
    if _DART_FLUTTER_SDK_LINE.search(text):
        return ["flutter", "test"]
    return ["dart", "test"]


def _suggest_node(root: Path) -> list[str] | None:
    text = _read_small_manifest(root, "package.json")
    if text is None:
        return None
    try:
        data = json.loads(text)
    except ValueError:
        return None
    scripts = data.get("scripts") if isinstance(data, dict) else None
    test = scripts.get("test") if isinstance(scripts, dict) else None
    if isinstance(test, str) and test.strip():
        return ["npm", "test"]
    return None


def _suggest_python(root: Path) -> list[str] | None:
    if detect_declared_tools(root).get("pytest"):
        return ["python", "-m", "pytest"]
    return None


def _suggest_java(root: Path) -> list[str] | None:
    if _exact_exists(root, "gradlew"):
        return ["./gradlew", "test"]
    if _exact_exists(root, "gradlew.bat"):
        return ["gradlew.bat", "test"]
    if _exact_exists(root, "pom.xml"):
        return ["mvn", "test"]
    return None


# One row per language, in the order suggestions are reported. A gate returns
# the argv list or None when the root files do not support a suggestion.
_SUGGESTED_CHECK_RULES: tuple[tuple[str, Any], ...] = (
    (
        "c_cpp",
        _suggest_fixed(["ctest", "--test-dir", "build", "--output-on-failure"], "CMakeLists.txt"),
    ),
    ("dotnet", _suggest_fixed(["dotnet", "test"])),
    ("dart", _suggest_dart),
    ("php", _suggest_fixed(["php", "vendor/bin/phpunit"], "phpunit.xml", "phpunit.xml.dist")),
    ("go", _suggest_fixed(["go", "test", "./..."])),
    ("rust", _suggest_fixed(["cargo", "test"])),
    ("node", _suggest_node),
    ("python", _suggest_python),
    ("platformio", _suggest_fixed(["pio", "test"])),
    ("java", _suggest_java),
    ("ruby", _suggest_fixed(["bundle", "exec", "rake", "test"], "Rakefile")),
)


def suggested_checks(repo_root: Path | str) -> list[dict[str, Any]]:
    """Checks the repository's own root manifests suggest. Never executed.

    Suggestions are not declared, passed or required checks and nothing is
    written. A malformed or oversized manifest yields no suggestion.
    """

    root = Path(repo_root)
    languages = detect_languages(root)
    suggestions: list[dict[str, Any]] = []
    for language, gate in _SUGGESTED_CHECK_RULES:
        if not languages.get(language):
            continue
        argv = gate(root)
        if argv:
            suggestions.append({"language": language, "command": argv})
    return suggestions


def detect_declared_tools(repo_root: Path | str) -> dict[str, bool]:
    """Bounded exact-path detection of declared tool configs."""

    root = Path(repo_root)
    return {
        tool: any(_exact_exists(root, rel) for rel in relatives)
        for tool, relatives in _TOOL_CONFIGS.items()
    }


def _which(executable: str) -> str | None:
    return shutil.which(executable)


def detect_installed_tools(tools: Iterable[str]) -> dict[str, bool]:
    """Zero-config probe of already-installed commands. Never installs."""

    return {tool: _which(tool) is not None for tool in tools}


def build_zero_config_profile(repo_root: Path | str) -> dict[str, Any]:
    """Deterministic, zero-config, fast profile from installed/declared state only."""

    root = Path(repo_root)
    languages = detect_languages(root)
    declared_tools = detect_declared_tools(root)
    installed_tools = detect_installed_tools(sorted(declared_tools.keys()))
    return {
        "schema_id": SCHEMA_ID,
        "repo_root": str(root),
        "languages": languages,
        "declared_tools": declared_tools,
        "installed_tools": installed_tools,
        "runnable_tools": sorted(
            tool
            for tool in declared_tools
            if declared_tools[tool] and installed_tools.get(tool, False)
        ),
    }


def _quality_config_path(repo_root: Path | str) -> Path | None:
    """Distinguish a genuinely absent policy from an invalid filesystem node."""
    path = Path(repo_root) / CONFIG_RELATIVE_PATH
    for node, expected in ((path.parent, stat.S_ISDIR), (path, stat.S_ISREG)):
        try:
            mode = node.lstat().st_mode
        except FileNotFoundError:
            return None
        except OSError as exc:
            raise MalformedConfigError(f"unreadable config: {exc}") from exc
        if not expected(mode):
            raise MalformedConfigError(f"nonregular quality config path: {node.name}")
    return path


def load_repo_config(repo_root: Path | str) -> dict[str, Any]:
    """Load repo-local .aiworkhub/quality.json. Fail closed on malformed config."""

    path = _quality_config_path(repo_root)
    if path is None:
        return {"checks": []}
    try:
        raw_text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise MalformedConfigError(f"unreadable config: {exc}") from exc
    try:
        data = json.loads(raw_text)
    except json.JSONDecodeError as exc:
        raise MalformedConfigError(f"invalid JSON in {CONFIG_RELATIVE_PATH}: {exc}") from exc
    if not isinstance(data, dict):
        raise MalformedConfigError(f"{CONFIG_RELATIVE_PATH} must be a JSON object")
    checks = data.get("checks", [])
    if not isinstance(checks, list):
        raise MalformedConfigError("'checks' must be a JSON array")
    for entry in checks:
        _validate_declared_check(entry)
    if not isinstance(data.get(LOW_DEBT_POLICY_KEY, False), bool):
        raise MalformedConfigError(f"'{LOW_DEBT_POLICY_KEY}' must be a JSON boolean")
    return data


def low_debt_policy_refusal(canonical_root: Path | str) -> str:
    """``""`` when this repository lets a LOW finding be debt, else why not.

    The one reader of ``low_confirmed_is_debt`` (NF-2026-02834). Callers pass
    the CANONICAL repository, never a candidate tree, so a candidate cannot
    switch the policy on for itself. Fail closed: an absent key is
    ``policy_off`` and an unreadable config is ``quality_config_malformed``.
    """

    try:
        enabled = load_repo_config(canonical_root).get(LOW_DEBT_POLICY_KEY, False)
    except MalformedConfigError:
        return "quality_config_malformed"
    return "" if enabled is True else "policy_off"


def repo_config_status(repo_root: Path | str) -> dict[str, Any]:
    """Return explicit repository quality-policy truth without executing it."""

    path = _quality_config_path(repo_root)
    if path is None:
        missing: dict[str, Any] = {
            "config_present": False,
            "declared_check_count": 0,
            "status": "unverified",
            "reason": "quality_config_missing",
        }
        # Suggestions only: never counted as declared, passed or required.
        suggestions = suggested_checks(repo_root)
        if suggestions:
            missing["suggested_checks"] = suggestions
        return missing
    config = load_repo_config(repo_root)
    count = len(config.get("checks") or [])
    return {
        "config_present": True,
        "declared_check_count": count,
        "status": "configured" if count else "unverified",
        "reason": "" if count else "quality_checks_empty",
    }


def repository_requires_explicit_human_approval(repo_root: Path | str) -> bool:
    """Whether the repository's own quality policy demands an OWNER approval.

    ``explicit_human_approval_required`` -- the same field a risk profile
    carries -- may be declared at the top level of ``.aiworkhub/quality.json``.
    Absent (the default) means a manager's ``confirm_high_risk`` clears a
    high/critical tier's approval requirement; ``true`` means only an
    owner-authenticated approval does. Fail closed: an unreadable or malformed
    policy, or a non-boolean value, requires the owner.
    """

    try:
        config = load_repo_config(repo_root)
    except MalformedConfigError:
        return True
    value = config.get("explicit_human_approval_required", False)
    if not isinstance(value, bool):
        return True
    return value


def high_risk_approval_satisfied(
    *,
    explicit_human_approval: bool,
    manager_high_risk_confirmed: bool,
    repository_requires_explicit_human_approval: bool,
) -> bool:
    """The one predicate that clears ``explicit_human_approval_missing``.

    An owner-authenticated approval always satisfies it. A manager's
    high-risk confirmation satisfies it only while the repository policy does
    not require explicit human approval. Neither is ever recorded as the other.
    """

    if explicit_human_approval:
        return True
    return bool(manager_high_risk_confirmed) and not (
        repository_requires_explicit_human_approval
    )


def assess_quality_policy_authority(
    canonical_root: Path | str,
    candidate_root: Path | str,
    *,
    changed_paths: Iterable[str] | None = None,
) -> dict[str, Any]:
    """Detect a candidate weakening its own declared quality policy.

    A candidate cannot lower its own acceptance bar by hollowing out
    ``.aiworkhub/quality.json``. Weakening is compared by CONTENT, not by count:
    a canonical check is preserved only when the candidate still declares a
    check with the same command identity, a path scope no narrower than the
    canonical one, and a ``minimum_risk`` no higher. Replacing a command with a
    no-op, narrowing its paths, or raising its ``minimum_risk`` all weaken the
    policy even when the number of checks is unchanged. Any unpreserved
    canonical check is an observed signal that escalates the risk tier -- it
    does not block the gate outright, but the escalated tier (medium+) then
    demands combined-tree and reviewer evidence the bare candidate cannot
    fabricate.

    An unreadable/malformed config on EITHER side makes the comparison
    impossible. That is its own outcome, ``unable_to_compare`` with ``weakened``
    None -- never ``weakened`` False, which would silently disable the detector
    the one time comparison cannot be performed. A malformed candidate is still
    separately failed closed by the completion gate via ``config_error``. This
    assessment reads only declared check descriptors and never executes a
    command.

    ``changed_paths`` is the coordinator's verified, complete candidate delta,
    never a worker declaration. A readable policy that differs from canonical
    but is not in that delta was not changed by the candidate: it is absent
    from a sparse workspace, or older because canonical moved on during the
    review. It inherits canonical policy, which acceptance must execute in the
    combined tree. Omit this argument when comparing two complete trees: any
    difference then counts. Changed/invalid candidate policy never inherits.
    """

    def _signatures(root: Path | str) -> list[dict[str, Any]] | None:
        """Return one content signature per declared check, or None when the
        config cannot be read/parsed at all (comparison is then impossible)."""

        try:
            config = load_repo_config(root)
        except MalformedConfigError:
            return None
        signatures: list[dict[str, Any]] = []
        for entry in config.get("checks") or []:
            command = tuple(str(part) for part in (entry.get("command") or ()))
            patterns = entry.get("paths")
            path_scope = (
                None
                if not patterns
                else frozenset(
                    str(pattern).strip().replace("\\", "/") for pattern in patterns
                )
            )
            minimum_risk = str(entry.get("minimum_risk") or RISK_LOW)
            signatures.append(
                {
                    "command": command,
                    "path_scope": path_scope,
                    "minimum_risk": minimum_risk,
                }
            )
        return signatures

    canonical_sigs = _signatures(canonical_root)
    candidate_sigs = _signatures(candidate_root)
    candidate_policy_source = "candidate"
    if changed_paths is not None and candidate_sigs not in (None, canonical_sigs):
        delta = {posixpath.normpath(str(path).replace("\\", "/")) for path in changed_paths}
        if not delta & {".aiworkhub", str(CONFIG_RELATIVE_PATH)}:
            candidate_sigs = canonical_sigs
            candidate_policy_source = "canonical_unchanged"
    canonical_ok = canonical_sigs is not None
    candidate_ok = candidate_sigs is not None
    canonical_count = len(canonical_sigs) if canonical_sigs is not None else 0
    candidate_count = len(candidate_sigs) if candidate_sigs is not None else 0

    if canonical_sigs is None or candidate_sigs is None:
        # The one state in which weakening cannot be ruled out is reported as
        # its own outcome, never as weakened=False.
        return {
            "schema_id": "aiworkhub.quality_policy_authority.v1",
            "weakened": None,
            "outcome": "unable_to_compare",
            "action": "none",
            "reason": (
                "quality_policy_unable_to_compare:"
                f"canonical_readable={str(canonical_ok).lower()},"
                f"candidate_readable={str(candidate_ok).lower()}"
            ),
            "escalation_signal": "",
            "blocks_gate": False,
            "canonical_declared_checks": canonical_count,
            "candidate_declared_checks": candidate_count,
            "canonical_config_readable": canonical_ok,
            "candidate_config_readable": candidate_ok,
            "candidate_policy_source": candidate_policy_source,
        }

    def _scope_preserved(
        canonical_scope: frozenset[str] | None,
        candidate_scope: frozenset[str] | None,
    ) -> bool:
        # None means "runs on every path" -- the broadest possible scope. A
        # candidate preserves scope only when it is at least as broad: an
        # all-paths canonical check demands an all-paths candidate, and a
        # scoped canonical check demands a candidate whose scope is a superset.
        if canonical_scope is None:
            return candidate_scope is None
        if candidate_scope is None:
            return True
        return canonical_scope <= candidate_scope

    def _preserved(canonical_sig: dict[str, Any]) -> bool:
        for candidate_sig in candidate_sigs:
            if candidate_sig["command"] != canonical_sig["command"]:
                continue
            if not _scope_preserved(
                canonical_sig["path_scope"], candidate_sig["path_scope"]
            ):
                continue
            if (
                _RISK_RANK[candidate_sig["minimum_risk"]]
                > _RISK_RANK[canonical_sig["minimum_risk"]]
            ):
                continue
            return True
        return False

    weakened_checks = [sig for sig in canonical_sigs if not _preserved(sig)]
    weakened = bool(weakened_checks)
    if weakened:
        action = "escalate_risk_tier"
        reason = (
            "quality_policy_self_weakened:"
            f"unpreserved_checks={len(weakened_checks)}/{canonical_count}:"
            "commands="
            + ",".join(
                (" ".join(sig["command"]) or "<empty>")
                for sig in weakened_checks[:8]
            )
        )
        signal = QUALITY_POLICY_SELF_WEAKENED_SIGNAL
    else:
        action = "none"
        reason = ""
        signal = ""
    return {
        "schema_id": "aiworkhub.quality_policy_authority.v1",
        "weakened": weakened,
        "outcome": "weakened" if weakened else "preserved",
        "action": action,
        "reason": reason,
        "escalation_signal": signal,
        "blocks_gate": False,
        "canonical_declared_checks": canonical_count,
        "candidate_declared_checks": candidate_count,
        "canonical_config_readable": canonical_ok,
        "candidate_config_readable": candidate_ok,
        "candidate_policy_source": candidate_policy_source,
    }


def _validate_declared_check(entry: Any) -> None:
    if not isinstance(entry, dict):
        raise MalformedConfigError("each declared check must be a JSON object")
    check_id = entry.get("id")
    if not isinstance(check_id, str) or not check_id.strip():
        raise MalformedConfigError("declared check missing non-empty 'id'")
    kind = entry.get("kind")
    if kind not in DECLARED_CHECK_KINDS:
        raise MalformedConfigError(f"declared check {check_id!r} has invalid 'kind': {kind!r}")
    command = entry.get("command")
    if not isinstance(command, list) or not command or not all(isinstance(part, str) for part in command):
        raise MalformedConfigError(
            f"declared check {check_id!r} 'command' must be a non-empty array of strings (shell=False only)"
        )
    paths = entry.get("paths")
    if paths is not None:
        if (
            not isinstance(paths, list)
            or not paths
            or len(paths) > MAX_CHECK_PATH_PATTERNS
            or not all(isinstance(pattern, str) and pattern.strip() for pattern in paths)
        ):
            raise MalformedConfigError(
                f"declared check {check_id!r} 'paths' must be a bounded non-empty array of patterns"
            )
        positive_count = 0
        for pattern in paths:
            normalized = pattern.strip().replace("\\", "/")
            if normalized.startswith("!"):
                normalized = normalized[1:].strip()
            else:
                positive_count += 1
            if (
                not normalized
                or len(normalized.encode("utf-8")) > MAX_CHECK_PATH_PATTERN_BYTES
                or normalized.startswith("/")
                or "\x00" in normalized
                or ".." in normalized.split("/")
            ):
                raise MalformedConfigError(
                    f"declared check {check_id!r} has unsafe path pattern"
                )
        if positive_count == 0:
            raise MalformedConfigError(
                f"declared check {check_id!r} 'paths' must contain at least one non-negated pattern"
            )
    minimum_risk = entry.get("minimum_risk")
    if minimum_risk is not None and minimum_risk not in _RISK_RANK:
        raise MalformedConfigError(
            f"declared check {check_id!r} has invalid 'minimum_risk': {minimum_risk!r}"
        )
    if "timeout_seconds" in entry:
        check_timeout = entry["timeout_seconds"]
        if (
            not isinstance(check_timeout, int)
            or isinstance(check_timeout, bool)
            or not MIN_CHECK_TIMEOUT_SECONDS <= check_timeout <= MAX_CHECK_TIMEOUT_SECONDS
        ):
            raise MalformedConfigError(
                f"declared check {check_id!r} 'timeout_seconds' must be an integer "
                f"from {MIN_CHECK_TIMEOUT_SECONDS} to {MAX_CHECK_TIMEOUT_SECONDS}: "
                f"{check_timeout!r}"
            )
    report = entry.get("report")
    if report is not None:
        if not isinstance(report, Mapping):
            raise MalformedConfigError(
                f"declared check {check_id!r} 'report' must be an object"
            )
        report_format = report.get("format")
        if report_format not in DECLARED_REPORT_FORMATS:
            raise MalformedConfigError(
                f"declared check {check_id!r} has invalid report format: {report_format!r}"
            )
        report_path = report.get("path")
        if not isinstance(report_path, str) or not report_path.strip():
            raise MalformedConfigError(
                f"declared check {check_id!r} report path must be non-empty"
            )
        normalized_report_path = report_path.strip().replace("\\", "/")
        if (
            len(normalized_report_path.encode("utf-8")) > MAX_CHECK_PATH_PATTERN_BYTES
            or normalized_report_path.startswith("/")
            or "\x00" in normalized_report_path
            or ".." in normalized_report_path.split("/")
            or any(char in normalized_report_path for char in "*?[]")
        ):
            raise MalformedConfigError(
                f"declared check {check_id!r} has unsafe report path"
            )
        min_percent = report.get("min_percent")
        if min_percent is not None:
            if report_format != "coverage_json" or isinstance(min_percent, bool):
                raise MalformedConfigError(
                    f"declared check {check_id!r} min_percent requires coverage_json"
                )
            try:
                numeric_minimum = float(min_percent)
            except (TypeError, ValueError) as exc:
                raise MalformedConfigError(
                    f"declared check {check_id!r} min_percent must be numeric"
                ) from exc
            if not 0.0 <= numeric_minimum <= 100.0:
                raise MalformedConfigError(
                    f"declared check {check_id!r} min_percent out of range"
                )


# The applicability skip reasons a combined-tree check may carry without
# blocking the parent fold, matched by explicit reason KIND -- the token before
# the first ':'. ``risk_below_minimum`` interpolates the tiers into its reason,
# so a fixed-string equality recognised only ``changed_paths_not_applicable``
# and silently missed its sibling: a check with ``minimum_risk`` critical on a
# high-tier card was then skipped for a reason the exemption could not match and
# became a permanent combined-tree blocker no tier could clear. Comparing the
# kind exactly -- never a prefix or a substring of the whole formatted string --
# also keeps a future reason that merely shares a prefix from being mistaken for
# an exempt one.
APPLICABILITY_SKIP_CHANGED_PATHS = "changed_paths_not_applicable"
APPLICABILITY_SKIP_RISK_BELOW_MINIMUM = "risk_below_minimum"
COMBINED_TREE_EXEMPT_SKIP_KINDS = frozenset(
    {APPLICABILITY_SKIP_CHANGED_PATHS, APPLICABILITY_SKIP_RISK_BELOW_MINIMUM}
)


def _applicability_skip_kind(summary: str) -> str:
    """Return the explicit reason KIND of a declared-check applicability skip.

    The kind is the token before the first ':' -- ``risk_below_minimum`` for the
    tier-interpolated reason and the whole string for
    ``changed_paths_not_applicable``. Callers compare it against the exact
    :data:`COMBINED_TREE_EXEMPT_SKIP_KINDS` set, so a formatted-value tail can
    never make an exempt reason look non-exempt (or a non-exempt reason exempt).
    """

    return summary.split(":", 1)[0]


def _combined_tree_skip_exempt(summary: str, *, parent_tier: str) -> bool:
    """Whether a skipped combined-tree check may pass without blocking the fold.

    ``changed_paths_not_applicable`` is unconditionally exempt: the check did not
    apply to this change at any tier.

    ``risk_below_minimum`` is exempt ONLY when the PARENT fold's own tier is also
    below the check's minimum. The distinction is the whole point:

    * parent high, check minimum critical -- no sub-gate tier could ever have run
      it, so blocking is unclearable and the check is exempt.
    * parent medium, check minimum medium, skipped because the sub-gate ran at
      low -- the check SHOULD have run and the sub-gate was mis-scoped. Blocking
      is the guarantee that a combined tree carries the parent's tier, and
      exempting it here would silently discard that guarantee.

    A malformed or unparseable reason is NOT exempt: an applicability claim that
    cannot be read is not an applicability claim.
    """

    kind = _applicability_skip_kind(summary)
    if kind == APPLICABILITY_SKIP_CHANGED_PATHS:
        return True
    if kind != APPLICABILITY_SKIP_RISK_BELOW_MINIMUM:
        return False
    _, _, tiers = summary.partition(":")
    _, _, minimum_risk = tiers.partition("<")
    minimum_risk = minimum_risk.strip()
    if minimum_risk not in _RISK_RANK or parent_tier not in _RISK_RANK:
        return False
    return _RISK_RANK[parent_tier] < _RISK_RANK[minimum_risk]


def _declared_check_applicability(
    entry: Mapping[str, Any],
    *,
    changed_paths: tuple[str, ...],
    effective_risk_tier: str,
) -> tuple[bool, str]:
    """Return deterministic applicability for one declared check.

    An absent ``paths`` selector preserves the historical always-run policy.
    Empty changed-path evidence also runs conservatively; filtering is only
    allowed when the caller supplied an exact task delta.
    """

    minimum_risk = str(entry.get("minimum_risk") or RISK_LOW)
    if _RISK_RANK[effective_risk_tier] < _RISK_RANK[minimum_risk]:
        return (
            False,
            f"{APPLICABILITY_SKIP_RISK_BELOW_MINIMUM}:{effective_risk_tier}<{minimum_risk}",
        )
    patterns = tuple(
        str(pattern).strip().replace("\\", "/")
        for pattern in (entry.get("paths") or ())
    )
    if not patterns or not changed_paths:
        return True, ""
    positive, negated = split_negated_globs(patterns)
    if not positive:
        # Fail closed: a negation-only selector never proves irrelevance.
        return True, ""
    for relative in changed_paths:
        if path_matches_globs(relative, positive, negated):
            return True, ""
    return False, APPLICABILITY_SKIP_CHANGED_PATHS


def split_negated_globs(patterns: Iterable[str]) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """Split repo path globs into (positive, ``!``-negated) pattern tuples."""

    patterns = tuple(patterns)
    positive = tuple(pattern for pattern in patterns if not pattern.startswith("!"))
    negated = tuple(
        pattern[1:].strip() for pattern in patterns if pattern.startswith("!")
    )
    return positive, negated


def path_matches_globs(
    relative: str, positive: Sequence[str], negated: Sequence[str] = ()
) -> bool:
    """The one changed-path glob matcher (declared checks, run_json_paths)."""

    normalized = relative.replace("\\", "/")
    return any(fnmatch.fnmatchcase(normalized, pattern) for pattern in positive) and not any(
        fnmatch.fnmatchcase(normalized, pattern) for pattern in negated
    )


def _windows_noncanonical_path_alias(value: str) -> bool:
    """Return whether a raw Windows path contains a dot/space alias."""

    raw_path = PureWindowsPath(value)
    components = list(raw_path.parts)
    if raw_path.anchor and components and components[0] == raw_path.anchor:
        components = components[1:]
    drive = raw_path.drive.replace("/", "\\")
    if drive.startswith("\\\\"):
        # PureWindowsPath stores a UNC server/share pair inside the anchor.
        # Validate those authority components instead of treating the whole
        # anchor like a drive-letter root.  Namespace markers remain harmless
        # components, while server/share aliases still fail closed.
        components = [
            part for part in drive.lstrip("\\").split("\\") if part
        ] + components
    return any(part != part.rstrip(" .") for part in components)


def _windows_path_component_chain_error(path: Path) -> str:
    """Reject symlink, junction, or other reparse components in a raw path.

    The Windows AppContainer validation lane cannot ``lstat`` directories
    above its granted ones (measured NF-2026-01752: WinError 5 on
    ``D:\\checkout\\.venv`` above the granted ``Scripts`` directory of
    the trusted interpreter).  A denied component is not trusted: it is
    accepted only when the strict final path of ``path`` names exactly the
    raw path, so no link or junction anywhere in the chain redirected it.
    Every component that can be inspected is still inspected.
    """

    components = list(path.parts)
    if path.anchor and components and components[0] == path.anchor:
        current = Path(path.anchor)
        components = components[1:]
    else:
        current = Path()
    uninspectable = False
    for component in components:
        current = current / component
        try:
            metadata = current.lstat()
        except FileNotFoundError:
            # Descendants cannot exist through a missing ancestor.  Strict
            # resolution below will produce the canonical not-found result.
            break
        except PermissionError:
            uninspectable = True
            continue
        except OSError:
            return "windows_path_component_inspection_failed"
        if stat.S_ISLNK(metadata.st_mode):
            return "windows_path_reparse_forbidden"
        try:
            is_junction = getattr(current, "is_junction", None)
            if callable(is_junction) and is_junction():
                return "windows_path_reparse_forbidden"
        except OSError:
            return "windows_path_component_inspection_failed"
        file_attributes = getattr(metadata, "st_file_attributes", 0)
        if file_attributes & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400):
            return "windows_path_reparse_forbidden"
    if uninspectable:
        try:
            final = path.resolve(strict=True)
        except (OSError, RuntimeError):
            return "windows_path_component_inspection_failed"
        if os.path.normcase(str(final)) != os.path.normcase(str(path)):
            return "windows_path_component_inspection_failed"
    return ""


def _windows_native_command_argv(argv: list[str]) -> tuple[list[str] | None, str]:
    """Resolve a Windows command to native executable argv or fail closed.

    Windows may ask ``cmd.exe`` to interpret ``.cmd``/``.bat`` files even
    when ``subprocess.run(..., shell=False)`` is used.  That violates this
    module's exact-argv contract because metacharacters in later arguments
    regain shell meaning.  Never return a batch file as argv[0].

    The one supported wrapper is npm's standard ``npm.cmd`` installation:
    execute its adjacent native ``node.exe`` with the exact, verified
    ``node_modules/npm/bin/npm-cli.js`` entry point.  Other batch wrappers and
    incomplete/non-standard npm layouts remain unavailable.
    """

    resolved = _which(argv[0])
    if resolved is None:
        return None, "command_not_found"
    raw_path = PureWindowsPath(resolved)
    if _windows_noncanonical_path_alias(resolved):
        return None, "windows_noncanonical_executable_alias"
    raw_suffix = raw_path.suffix.casefold()
    native_suffixes = {".exe", ".com"}
    batch_suffixes = {".cmd", ".bat"}
    if raw_suffix not in native_suffixes | batch_suffixes:
        return None, "windows_non_native_executable_forbidden"
    unresolved = Path(resolved)
    component_error = _windows_path_component_chain_error(unresolved)
    if component_error:
        return None, component_error
    try:
        executable = unresolved.resolve(strict=True)
    except FileNotFoundError:
        return None, "command_not_found"
    except (OSError, RuntimeError):
        return None, "windows_executable_resolution_failed"
    executable_suffix = executable.suffix.casefold()
    if raw_suffix in native_suffixes:
        if executable_suffix not in native_suffixes or not executable.is_file():
            return None, "windows_native_executable_unavailable"
        return [str(executable), *argv[1:]], ""
    if executable_suffix not in batch_suffixes:
        return None, "windows_batch_wrapper_forbidden"
    if (
        PureWindowsPath(argv[0]).name.casefold() not in {"npm", "npm.cmd"}
        or executable.name.casefold() != "npm.cmd"
    ):
        return None, "windows_batch_wrapper_forbidden"
    if not executable.is_file():
        return None, "npm_native_entrypoint_unavailable"
    try:
        install_root = executable.parent.resolve(strict=True)
        node = install_root / "node.exe"
        npm_cli = install_root / "node_modules" / "npm" / "bin" / "npm-cli.js"
        for entrypoint in (node, npm_cli):
            component_error = _windows_path_component_chain_error(entrypoint)
            if component_error:
                return None, component_error
        if (
            node.is_symlink()
            or npm_cli.is_symlink()
            or not node.is_file()
            or not npm_cli.is_file()
        ):
            return None, "npm_native_entrypoint_unavailable"
        node = node.resolve(strict=True)
        npm_cli = npm_cli.resolve(strict=True)
    except (OSError, RuntimeError):
        return None, "npm_native_entrypoint_unavailable"
    if node.parent != install_root or npm_cli != (
        install_root / "node_modules" / "npm" / "bin" / "npm-cli.js"
    ):
        return None, "npm_native_entrypoint_unavailable"
    return [str(node), str(npm_cli), *argv[1:]], ""


TIMEOUT_STREAM_TAIL_BYTES = 8 * 1024


def _timeout_stream_tail(captured: bytes | str | None) -> str:
    """Return at most TIMEOUT_STREAM_TAIL_BYTES of a timed-out stream's end."""

    if captured is None:
        return ""
    raw = captured if isinstance(captured, bytes) else captured.encode("utf-8", errors="replace")
    return raw[-TIMEOUT_STREAM_TAIL_BYTES:].decode("utf-8", errors="replace")


# NF-2026-02284: repository-wide inputs a declared command may need. A sparse
# validation tree can lack them (ruff E902 on scripts/, "No module named" for an
# unchanged module, pytest collecting no tests, npm --prefix vscode-extension
# ENOENT on its package.json); they are filled in from the canonical toolchain
# root so the tree becomes canonical + candidate (NF-2026-00970 added vscode-extension).
# NF-2026-00983 added docs/assets: vscode-extension/test/extension-static.test.js
# asserts the README raster assets exist under repoRoot/docs/assets. Its other
# repoRoot reads (src/aiworkhub/server.py, dashboard_static) and package-vsix.js
# repositoryRoot reads (src/aiworkhub/_version.py, vscode-extension/package.json,
# vscode-extension/extension.js) are already under src and vscode-extension; the
# extension suite reads no other repo-root path.
# NF-2026-03055: the root-level tool config files the declared checks read
# (ruff, pytest, mypy settings) are file entries of the same listing: without
# pyproject.toml ruff runs with no project config. The git pathspec lists a
# file exactly as it lists a directory, and the fill, containment and
# remove-after-checks rules are identical.
SPARSE_TOOLCHAIN_INPUT_ROOTS = (
    "docs/assets", "scripts", "src", "tests", "vscode-extension",
    "pyproject.toml", "ruff.toml", ".ruff.toml",
)
_SPARSE_FILL_SKIPPED_DIRS = frozenset({"__pycache__"})
SPARSE_FILL_GIT_TIMEOUT_SECONDS = 60
# Variables git honours over ``-C``: inherited, they would list another index.
_SPARSE_FILL_GIT_ENV_OVERRIDES = frozenset({
    "GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_COMMON_DIR",
    "GIT_OBJECT_DIRECTORY", "GIT_NAMESPACE",
})
_SPARSE_FILL_FILLED = "filled"
_SPARSE_FILL_EXISTS = "exists"
_SPARSE_FILL_REFUSED = "refused"
# NF-2026-02589: one fill reads every byte from ONE resolved snapshot. A ref
# that moves under the fill restarts it from the new commit, at most this many
# times; after that the fill fails closed with SPARSE_FILL_HEAD_MOVED_ERROR.
SPARSE_FILL_SNAPSHOT_ATTEMPTS = 3
SPARSE_FILL_HEAD_MOVED_ERROR = (
    f"sparse_fill_head_moved:attempts={SPARSE_FILL_SNAPSHOT_ATTEMPTS}"
)
# Regular blob modes only (value: executable); links and gitlinks are skipped.
_SPARSE_FILL_REGULAR_MODES = {"100644": False, "100755": True}
_SPARSE_SNAPSHOT_VALIDATION_HEAD = "validation_head"
_SPARSE_SNAPSHOT_TOOLCHAIN_HEAD = "toolchain_head"
_SPARSE_SNAPSHOT_TOOLCHAIN_INDEX = "toolchain_index"
# Git's own per-directory attribute file name: staged so checkout honours eol/text.
_SPARSE_ATTRIBUTES_BASENAME = ".gitattributes"


@dataclass(frozen=True)
class SparseFillResult:
    """Receipt of one sparse toolchain fill.

    ``filled`` are the sorted repo-relative paths copied in; ``refused``
    counts destinations skipped because a symlink, junction or other reparse
    point (or an uninspectable component) sits between the validation root and
    the destination; ``error`` names why nothing was filled at all (the
    tracked-file listing failed) and is empty otherwise.
    """

    filled: tuple[str, ...] = ()
    refused: int = 0
    error: str = ""
    # NF-2026-02294: directories absent before the fill that it may have
    # created; with ``filled`` this is the exact set cleanup removes. Not part
    # of the receipt's identity.
    created_dirs: tuple[str, ...] = field(default=(), compare=False)
    # NF-2026-02589: ``<source>:<oid>`` of the one snapshot every filled byte
    # was read from. Not part of the receipt's identity.
    snapshot: str = field(default="", compare=False)


@dataclass(frozen=True)
class _SparseBlob:
    """One snapshot blob: its bytes and whether its git mode is 100755."""

    data: bytes
    executable: bool = False


@dataclass(frozen=True)
class _SparseSnapshot:
    """The one tree a fill reads: where it lives and what it lists.

    ``oid`` is the commit for a HEAD source and the listing digest for the
    unborn-HEAD index source; ``entries`` are ``(relative, blob_oid,
    executable)`` regular files under ``SPARSE_TOOLCHAIN_INPUT_ROOTS``.
    ``attribute_entries`` are the same snapshot's ``.gitattributes`` files
    (root and nested): staged for conversion only, never filled by themselves.
    """

    source: str
    git_root: Path
    oid: str
    entries: tuple[tuple[str, str, bool], ...] = ()
    attribute_entries: tuple[tuple[str, str, bool], ...] = ()

    @property
    def label(self) -> str:
        return f"{self.source}:{self.oid}"


def _sparse_fill_git(
    git_root: Path,
    args: Sequence[str],
    *,
    label: str = "git_ls_files",
    stdin_bytes: bytes | None = None,
    extra_env: Mapping[str, str] | None = None,
) -> tuple[subprocess.CompletedProcess[bytes] | None, str]:
    """Run one bounded git command in ``git_root``, or name why it could not run.

    Variables git honours over ``-C`` are scrubbed so another index is never
    read; ``extra_env`` is applied after the scrub (the private index of a
    checkout). The error strings keep the listing's historical ``label`` prefix.
    """

    env = {
        key: value for key, value in _process_environ.items()
        if key.upper() not in _SPARSE_FILL_GIT_ENV_OVERRIDES
    }
    env.update(extra_env or {})
    stdin_kwargs: dict[str, Any] = (
        {"input": stdin_bytes} if stdin_bytes is not None
        else {"stdin": subprocess.DEVNULL}
    )
    try:
        completed = subprocess.run(
            ["git", "-C", str(git_root), *args],
            capture_output=True,
            timeout=SPARSE_FILL_GIT_TIMEOUT_SECONDS,
            check=False,
            env=env,
            **stdin_kwargs,
        )
    except subprocess.TimeoutExpired:
        return None, f"{label}_timeout:{SPARSE_FILL_GIT_TIMEOUT_SECONDS}s"
    except (OSError, subprocess.SubprocessError) as exc:
        return None, f"{label}_unavailable:{type(exc).__name__}"
    return completed, ""


def _sparse_relative(name: str) -> str:
    """A repo-relative posix path from a git listing, or '' when it escapes."""

    relative = posixpath.normpath(name) if name else ""
    if (
        not relative
        or relative == "."
        or relative.startswith(("/", "../"))
        or relative == ".."
    ):
        return ""
    return relative


def _sparse_head_oid(git_root: Path) -> tuple[str, str]:
    """``HEAD^{commit}`` of ``git_root``; '' when unborn or not a repository."""

    probe, error = _sparse_fill_git(
        git_root, ("rev-parse", "--verify", "-q", "HEAD^{commit}")
    )
    if probe is None:
        return "", error
    if probe.returncode != 0:
        return "", ""
    return probe.stdout.decode("ascii", errors="replace").strip(), ""


def _sparse_is_own_toplevel(validation_root: Path) -> tuple[bool, str]:
    """True when ``git rev-parse --show-toplevel`` names ``validation_root`` itself."""

    probe, error = _sparse_fill_git(validation_root, ("rev-parse", "--show-toplevel"))
    if probe is None:
        return False, error
    if probe.returncode != 0:
        return False, ""
    top = probe.stdout.decode("utf-8", errors="replace").strip()
    if not top:
        return False, ""
    try:
        return os.path.normcase(str(Path(top).resolve())) == os.path.normcase(
            str(validation_root.resolve())
        ), ""
    except OSError:
        return False, ""


def _sparse_snapshot_listing(
    source: str,
    git_root: Path,
    oid: str,
    *,
    paths: Sequence[str] = SPARSE_TOOLCHAIN_INPUT_ROOTS,
    basename: str = "",
) -> tuple[tuple[tuple[str, str, bool], ...], str, str]:
    """``(entries, listing_digest, error)`` of one snapshot's regular files.

    A commit is listed with ``git ls-tree -r -z --full-tree``; the unborn-HEAD
    index with ``git ls-files -s -z`` (stage 0 only). Only modes 100644/100755
    are kept. A failed listing never falls back to a working-tree walk.
    ``paths`` limits the listing (default: the toolchain input roots; empty
    lists the whole snapshot) and ``basename`` keeps only entries with that
    file name.
    """

    from_index = source == _SPARSE_SNAPSHOT_TOOLCHAIN_INDEX
    args: tuple[str, ...] = (
        ("ls-files", "-s", "-z", "--", *paths)
        if from_index
        else ("ls-tree", "-r", "-z", "--full-tree", oid, "--", *paths)
    )
    listing, error = _sparse_fill_git(git_root, args)
    if listing is None:
        return (), "", error
    if listing.returncode != 0:
        return (), "", f"git_ls_files_failed:returncode={listing.returncode}"
    entries: dict[str, tuple[str, bool]] = {}
    for record in listing.stdout.split(b"\0"):
        meta, separator, raw_name = record.partition(b"\t")
        if not separator:
            continue
        fields_ = meta.decode("ascii", errors="replace").split()
        if len(fields_) != 3:
            continue
        if from_index:
            mode, blob_oid, stage = fields_
            if stage != "0":
                continue
        else:
            mode, kind, blob_oid = fields_
            if kind != "blob":
                continue
        executable = _SPARSE_FILL_REGULAR_MODES.get(mode)
        if executable is None:
            continue
        relative = _sparse_relative(raw_name.decode("utf-8", errors="replace"))
        if relative and (not basename or posixpath.basename(relative) == basename):
            entries[relative] = (blob_oid, executable)
    digest = hashlib.sha256(listing.stdout).hexdigest()
    return (
        tuple(
            (relative, entries[relative][0], entries[relative][1])
            for relative in sorted(entries)
        ),
        digest,
        "",
    )


def _resolve_sparse_snapshot(
    validation_root: Path, toolchain_root: Path, *, with_entries: bool
) -> tuple[_SparseSnapshot | None, str]:
    """Resolve the ONE snapshot a fill reads, or name why it cannot.

    (a) A validation tree that is its own git toplevel reads its own
    ``HEAD^{commit}`` (a linked worktree shares the object store). (b)
    Otherwise the toolchain root's ``HEAD^{commit}``. (c) An unborn toolchain
    ``HEAD`` reads the toolchain index's staged blobs; its ``oid`` is the
    listing digest, so that source is always listed.
    """

    own_tree, error = _sparse_is_own_toplevel(validation_root)
    if error:
        return None, error
    source, git_root, oid = "", toolchain_root, ""
    if own_tree:
        oid, error = _sparse_head_oid(validation_root)
        if error:
            return None, error
        if oid:
            source, git_root = _SPARSE_SNAPSHOT_VALIDATION_HEAD, validation_root
    if not source:
        oid, error = _sparse_head_oid(toolchain_root)
        if error:
            return None, error
        source = (
            _SPARSE_SNAPSHOT_TOOLCHAIN_HEAD if oid else _SPARSE_SNAPSHOT_TOOLCHAIN_INDEX
        )
    entries: tuple[tuple[str, str, bool], ...] = ()
    attribute_entries: tuple[tuple[str, str, bool], ...] = ()
    if with_entries or source == _SPARSE_SNAPSHOT_TOOLCHAIN_INDEX:
        entries, digest, error = _sparse_snapshot_listing(source, git_root, oid)
        if error:
            return None, error
        if source == _SPARSE_SNAPSHOT_TOOLCHAIN_INDEX:
            oid = digest
    if with_entries:
        # Every .gitattributes of the SAME snapshot, wherever it lives: the
        # fill stages them so git applies the repository's text/eol rules.
        attribute_entries, _digest, error = _sparse_snapshot_listing(
            source, git_root, oid if source != _SPARSE_SNAPSHOT_TOOLCHAIN_INDEX else "",
            paths=(), basename=_SPARSE_ATTRIBUTES_BASENAME,
        )
        if error:
            return None, error
    return _SparseSnapshot(
        source=source, git_root=git_root, oid=oid, entries=entries,
        attribute_entries=attribute_entries,
    ), ""


def _checkout_sparse_blobs(
    git_root: Path,
    temp_repo: Path,
    entries: Sequence[tuple[str, str, bool]],
    *,
    attribute_entries: Sequence[tuple[str, str, bool]] = (),
) -> tuple[dict[str, bytes], str]:
    """Each wanted snapshot entry's checkout bytes, keyed by relative path.

    The entries' blob oids are staged into a private index and written by ONE
    ``git checkout-index`` into a request-scoped scratch directory, so git
    applies the repository's own eol conversion and smudge filters: a filled
    file is byte-identical to what a checkout of the snapshot writes (a raw
    blob would drop an autocrlf CRLF). ``attribute_entries`` (the snapshot's
    ``.gitattributes`` files, root and nested) are staged into the same private
    index so git resolves text/eol attributes exactly as a real checkout does,
    but only ``entries`` are written out. Nothing is read from a working tree
    and the scratch is disposed before returning.
    """

    if not entries:
        return {}, ""
    try:
        scratch = runtime_temp.short_temp_dir(temp_repo)
    except (runtime_temp.RuntimeTempError, OSError) as exc:
        return {}, f"git_checkout_index_unavailable:{type(exc).__name__}"
    try:
        index_env = {"GIT_INDEX_FILE": str(scratch / "index")}
        staged_entries = {relative: (oid, exe) for relative, oid, exe in attribute_entries}
        staged_entries.update({relative: (oid, exe) for relative, oid, exe in entries})
        staged, error = _sparse_fill_git(
            git_root, ("update-index", "-z", "--index-info"), label="git_update_index",
            stdin_bytes=b"".join(
                f"{'100755' if exe else '100644'} {oid}\t{relative}\0".encode("utf-8")
                for relative, (oid, exe) in sorted(staged_entries.items())
            ),
            extra_env=index_env,
        )
        if staged is None:
            return {}, error
        if staged.returncode != 0:
            return {}, f"git_update_index_failed:returncode={staged.returncode}"
        out = scratch / "out"
        out.mkdir()
        written, error = _sparse_fill_git(
            git_root, ("checkout-index", "-z", "--stdin", f"--prefix={out.as_posix()}/"),
            label="git_checkout_index",
            stdin_bytes=b"".join(f"{relative}\0".encode("utf-8") for relative, _o, _e in entries),
            extra_env=index_env,
        )
        if written is None:
            return {}, error
        if written.returncode != 0:
            return {}, f"git_checkout_index_failed:returncode={written.returncode}"
        blobs: dict[str, bytes] = {}
        for relative, _oid, _exe in entries:
            try:
                blobs[relative] = (out / relative).read_bytes()
            except OSError:
                return {}, f"git_checkout_index_missing:{relative}"
        return blobs, ""
    finally:
        try:
            runtime_temp.dispose_request_temp(scratch, repo=temp_repo)
        except (runtime_temp.RuntimeTempError, OSError):
            # Owner-stamped: terminal_log_retention reclaims an orphan scratch.
            pass


def _sparse_destination_refused(validation_root: Path, relative: str) -> bool:
    """True when an existing ancestor below the root is a link or reparse point.

    Components are inspected with ``lstat`` from ``validation_root``
    (exclusive) down to the destination's parent; the first missing component
    ends the walk because nothing deeper can exist. A component that cannot be
    inspected is refused (fail closed).
    """

    current = validation_root
    for part in relative.split("/")[:-1]:
        current = current / part
        try:
            info = os.lstat(current)
        except FileNotFoundError:
            return False
        except OSError:
            return True
        if stat.S_ISLNK(info.st_mode) or os.path.islink(current):
            return True
        if getattr(info, "st_file_attributes", 0) & getattr(
            stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400
        ):
            return True
    return False


def _copy_sparse_input(blob: _SparseBlob, validation_root: Path, relative: str) -> str:
    """Write one snapshot blob's bytes; never overwrite, never write through links.

    Returns ``filled``, ``exists`` (the exclusive create lost) or ``refused``
    (a link/junction ancestor, or a parent resolving outside the validation
    root). A 100755 blob gains execute bits wherever the created file has read
    bits (POSIX only; a 100644 blob keeps the creation mode). Any failure after
    the exclusive create removes the partial destination and re-raises.
    """

    destination = validation_root / relative
    if _sparse_destination_refused(validation_root, relative):
        return _SPARSE_FILL_REFUSED
    destination.parent.mkdir(parents=True, exist_ok=True)
    if _sparse_destination_refused(validation_root, relative):
        return _SPARSE_FILL_REFUSED
    if not destination.parent.resolve().is_relative_to(validation_root.resolve()):
        return _SPARSE_FILL_REFUSED
    try:
        writer = destination.open("xb")
    except FileExistsError:
        return _SPARSE_FILL_EXISTS
    try:
        with writer:
            shutil.copyfileobj(io.BytesIO(blob.data), writer)
        if blob.executable and not platform_io.is_windows():
            mode = stat.S_IMODE(os.stat(destination).st_mode)
            wanted = mode | ((mode & 0o444) >> 2)
            if wanted != mode:
                os.chmod(destination, wanted)
    except BaseException:
        try:
            destination.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    return _SPARSE_FILL_FILLED


def _fill_sparse_snapshot(
    root: Path, snapshot: _SparseSnapshot, changed: set[str], temp_repo: Path
) -> SparseFillResult:
    """One fill attempt: copy the snapshot's absent, unchanged entries into ``root``.

    ``temp_repo`` owns the request-scoped checkout scratch (the toolchain root).
    """

    missing: list[tuple[str, str, bool]] = []
    for relative, blob_oid, executable in snapshot.entries:
        if relative in changed or _SPARSE_FILL_SKIPPED_DIRS.intersection(
            relative.split("/")
        ):
            continue
        destination = root / relative
        if destination.exists() or destination.is_symlink():
            continue
        missing.append((relative, blob_oid, executable))
    if not missing:
        return SparseFillResult(snapshot=snapshot.label)
    blobs, error = _checkout_sparse_blobs(
        snapshot.git_root, temp_repo, missing,
        attribute_entries=snapshot.attribute_entries,
    )
    if error:
        # Fail closed, as a copy failure always has: no check may run on a
        # sparse tree missing its inputs. Nothing was written yet.
        raise OSError(f"sparse_fill_blob_read_failed:{error}")
    missing_paths = [relative for relative, _oid, _exe in missing]
    # Directories the fill may create: every ancestor below the root that is
    # absent now. Recorded before any copy so cleanup removes only these (and
    # only while empty); a pre-existing directory is never listed.
    absent_dirs: set[str] = set()
    for relative in missing_paths:
        parts = relative.split("/")[:-1]
        for depth in range(1, len(parts) + 1):
            directory = "/".join(parts[:depth])
            if not os.path.lexists(root / directory):
                absent_dirs.add(directory)
    capacity = parallelism.get_cpu_capacity()
    workers, _selection = parallelism.compute_worker_count(
        candidate_count=len(missing), reserve=max(1, capacity // 4)
    )
    try:
        with parallelism.worker_pool_scope(), ThreadPoolExecutor(
            max_workers=max(1, workers)
        ) as pool:
            outcomes = list(pool.map(
                lambda item: _copy_sparse_input(
                    _SparseBlob(blobs[item[0]], item[2]), root, item[0]
                ),
                missing,
            ))
    except BaseException as fill_error:
        # A copy failure propagates (fail closed). Every path in ``missing``
        # was absent before the fill, so whatever regular file sits there now
        # (a partial copy included) is fill residue and must not outlive it.
        try:
            _remove_sparse_fill(root, SparseFillResult(
                filled=tuple(sorted(missing_paths)),
                created_dirs=tuple(sorted(absent_dirs)),
            ))
        except OSError as cleanup_error:
            # The copy failure (or interrupt) stays the raised exception; the
            # cleanup leftover rides along as a note instead of replacing it.
            fill_error.add_note(str(cleanup_error))
        raise
    return SparseFillResult(
        filled=tuple(sorted(
            relative for relative, outcome in zip(missing_paths, outcomes)
            if outcome == _SPARSE_FILL_FILLED
        )),
        refused=sum(1 for outcome in outcomes if outcome == _SPARSE_FILL_REFUSED),
        created_dirs=tuple(sorted(absent_dirs)),
        snapshot=snapshot.label,
    )


def _fill_sparse_toolchain_inputs(
    validation_root: Path | str,
    toolchain_root: Path | str | None,
    changed_paths: Iterable[str],
) -> SparseFillResult:
    """Fill tracked canonical docs/assets/scripts/src/tests/vscode-extension files a sparse tree lacks.

    NF-2026-02589: every filled byte comes from ONE resolved snapshot read
    from the git object store, never from a working tree (see
    ``_resolve_sparse_snapshot`` for the order: the validation tree's own
    ``HEAD``, else the toolchain ``HEAD``, else the unborn-HEAD toolchain
    index). Candidates are that snapshot's regular files under
    ``SPARSE_TOOLCHAIN_INPUT_ROOTS``; a listing failure fills nothing and names
    the reason in ``SparseFillResult.error``. A file is copied only when it is
    absent from the validation tree AND its repo-relative posix path is not in
    ``changed_paths``: a candidate deletion is a changed path, so it stays
    deleted and the check fails honestly. An existing file is never
    overwritten, so the candidate's bytes are what every check sees, and a
    destination reached through a symlink or junction is refused and counted.
    If the snapshot ref moved while copying, the fill is removed and restarts
    from the new ref, at most ``SPARSE_FILL_SNAPSHOT_ATTEMPTS`` times; then it
    returns ``SPARSE_FILL_HEAD_MOVED_ERROR`` with nothing left behind.
    ``toolchain_root=None`` (the full-tree path) or the validation tree itself
    fills nothing. A copy failure other than "already exists" propagates (fail
    closed) and leaves no partial destination.
    """

    if toolchain_root is None:
        return SparseFillResult()
    root = Path(validation_root)
    source_root = Path(toolchain_root)
    if source_root.resolve() == root.resolve():
        return SparseFillResult()
    changed = {
        posixpath.normpath(str(path).strip().replace("\\", "/"))
        for path in changed_paths
        if str(path).strip()
    }
    for _attempt in range(SPARSE_FILL_SNAPSHOT_ATTEMPTS):
        snapshot, error = _resolve_sparse_snapshot(root, source_root, with_entries=True)
        if snapshot is None:
            return SparseFillResult(error=error)
        result = _fill_sparse_snapshot(root, snapshot, changed, source_root)
        if result.error or not result.filled:
            # Nothing was written, so nothing can be torn.
            return result
        again, again_error = _resolve_sparse_snapshot(root, source_root, with_entries=False)
        if again is not None and again.label == snapshot.label:
            return result
        # The ref moved (or can no longer be resolved) under the fill: undo
        # it. A cleanup failure propagates.
        _remove_sparse_fill(root, result)
        if again is None:
            # Name the real cause instead of reporting a HEAD move.
            return SparseFillResult(error=again_error)
        # The ref moved: restart from the current ref.
    return SparseFillResult(error=SPARSE_FILL_HEAD_MOVED_ERROR)


def _remove_sparse_fill(
    validation_root: Path | str, fill: SparseFillResult
) -> None:
    """Remove exactly what one fill created, leaving the tree as it was.

    Only ``fill.filled`` files are unlinked (a link or non-file at that path
    is not ours and is left alone), then ``fill.created_dirs`` are removed
    deepest first with ``rmdir`` so a directory that gained other content is
    kept. Every removal is attempted; if a created file could not be removed
    an ``OSError`` naming the leftovers is raised after the sweep (fail
    closed: a sealed tree must not silently keep fill residue).
    """

    root = Path(validation_root)
    leftovers: list[str] = []
    for relative in fill.filled:
        target = root / relative
        try:
            if target.is_symlink() or not target.is_file():
                continue
            target.unlink()
        except FileNotFoundError:
            continue
        except OSError:
            leftovers.append(relative)
    for directory in sorted(
        fill.created_dirs, key=lambda item: item.count("/"), reverse=True
    ):
        target = root / directory
        try:
            if target.is_symlink():
                continue
            # A created directory the checks imported from holds a bytecode
            # cache that is not fill content but would keep it alive. Drop it
            # only when it is a real directory of regular ``*.pyc`` files and
            # nothing but it would keep the directory; anything else stays.
            cache = target / "__pycache__"
            if (
                cache.is_dir()
                and not cache.is_symlink()
                and [entry.name for entry in target.iterdir()] == ["__pycache__"]
            ):
                cached = list(cache.iterdir())
                if all(
                    entry.suffix == ".pyc"
                    and entry.is_file()
                    and not entry.is_symlink()
                    for entry in cached
                ):
                    for entry in cached:
                        entry.unlink()
                    cache.rmdir()
            target.rmdir()
        except OSError:
            continue
    if leftovers:
        raise OSError(
            "sparse_fill_cleanup_failed:" + ",".join(sorted(leftovers))
        )


def _run_command_array(
    command: Iterable[str],
    *,
    cwd: Path,
    timeout_seconds: int,
    execution_receipt: dict[str, Any] | None = None,
    toolchain_root: Path | None = None,
    sandbox_workspace: Any = None,
) -> tuple[str, str, str, float]:
    """Run one exact argv array, shell=False. Returns (status, stdout, stderr, duration)."""

    declared_argv = list(command)
    argv = [sys.executable if part == "{python}" else part for part in declared_argv]
    resolution = "declared"
    module = declared_argv[2] if len(declared_argv) >= 3 else ""
    pytest_entrypoint = None
    if module == "pytest" and toolchain_root is not None:
        relative = Path(
            ".venv/Scripts/pytest.exe"
            if platform_io.is_windows()
            else ".venv/bin/pytest"
        )
        candidate = toolchain_root / relative
        if candidate.is_file() and (
            platform_io.is_windows() or candidate.stat().st_mode & stat.S_IXUSR
        ):
            pytest_entrypoint = str(candidate)
    if pytest_entrypoint is not None:
        argv = [pytest_entrypoint, *declared_argv[3:]]
        resolution = "python_module_policy_toolchain_entrypoint"
    elif (
        len(declared_argv) >= 3
        and declared_argv[0] == "{python}"
        and declared_argv[1] == "-m"
        and declared_argv[2] in {"mypy", "ruff"}
        and importlib.util.find_spec(declared_argv[2]) is None
    ):
        # The MCP runtime may intentionally use a minimal system interpreter
        # while repository quality tools are installed as trusted PATH
        # entrypoints. Preserve the declared semantic command, but execute the
        # exact installed CLI when that interpreter cannot import the module.
        # The allowlist prevents an arbitrary ``-m`` name from becoming a PATH
        # lookup, and Windows still passes through the native-executable guard.
        module_entrypoint = _which(declared_argv[2])
        if module_entrypoint is not None:
            argv = [module_entrypoint, *declared_argv[3:]]
            resolution = "python_module_path_entrypoint"
    if os.name == "nt" and argv and argv[0] in {"python", "python3"}:
        # Repository quality manifests are shared across hosts. Windows does
        # not consistently install the POSIX ``python3`` launcher alias, so
        # bind that interpreter token to the already-running trusted runtime.
        argv[0] = sys.executable
    # NF-2026-02804: a declared check executes candidate code, so it runs in
    # the request's validation sandbox (worker_workspace.run_validations).
    # Only when that sandbox cannot run it at all does it run on the host, and
    # the receipt then says host_unsandboxed so no reuse record is written.
    unsandboxed_reason = "no_sandbox_workspace"
    if sandbox_workspace is not None:
        sandboxed, sandbox_timeout_line, unsandboxed_reason = _run_in_validation_sandbox(
            sandbox_workspace, argv, cwd=cwd, timeout_seconds=timeout_seconds
        )
        if not unsandboxed_reason:
            if execution_receipt is not None:
                execution_receipt.update(
                    {
                        "declared_command": declared_argv,
                        "executed_command": list(argv),
                        "command_resolution": resolution,
                        "execution_isolation": DECLARED_CHECK_SANDBOXED,
                    }
                )
                if sandbox_timeout_line:
                    execution_receipt["timeout_line"] = sandbox_timeout_line
            return sandboxed
    if execution_receipt is not None and sandbox_workspace is not None:
        # A direct caller that offered no workspace keeps its receipt contract
        # unchanged; _declared_check_isolation still reads the missing mark as
        # host_unsandboxed (fail closed), so such a row is never reused.
        execution_receipt["execution_isolation"] = HOST_UNSANDBOXED
        execution_receipt["sandbox_unavailable"] = unsandboxed_reason
    start = time.monotonic()
    if os.name == "nt" and argv:
        native_argv, resolution_error = _windows_native_command_argv(argv)
        if native_argv is None:
            return (
                STATUS_NOT_AVAILABLE,
                "",
                resolution_error,
                time.monotonic() - start,
            )
        argv = native_argv
    # NF-2026-01180: each pytest gate child gets its own short in-repo basetemp
    # (runtime_temp's short root) instead of pytest's system-temp default, and
    # that scratch is disposed in the ``finally`` around the child below. Non-
    # pytest argv is never touched. Created after the Windows native-argv
    # resolution so its early return cannot leak a scratch directory.
    scratch: Path | None = None
    scratch_repo: Path | None = None
    is_pytest = pytest_entrypoint is not None or declared_argv[1:3] == ["-m", "pytest"]
    if is_pytest:
        scratch_repo = Path(toolchain_root) if toolchain_root is not None else Path(cwd)
        try:
            scratch = runtime_temp.short_temp_dir(scratch_repo)
        except (runtime_temp.RuntimeTempError, OSError):
            return STATUS_NOT_AVAILABLE, "", "pytest_basetemp_unavailable", time.monotonic() - start
        argv = runtime_temp.pytest_basetemp_argv(argv, scratch)
    if execution_receipt is not None:
        execution_receipt.update(
            {
                "declared_command": declared_argv,
                "executed_command": list(argv),
                "command_resolution": resolution,
            }
        )
    try:
        # The check runs against the candidate tree (cwd). An inherited
        # AIWORKHUB_REPO_ROOT / AIWORKHUB_REPO binds core.repo_root to the
        # canonical repo and trips repo_root_env_mismatch for any candidate test
        # that binds its own repo, so drop both (key match is case-insensitive).
        env = {
            key: value
            for key, value in _process_environ.items()
            if key.upper() not in {"AIWORKHUB_REPO_ROOT", "AIWORKHUB_REPO"}
        }
        candidate_src = cwd / "src"
        if candidate_src.is_dir():
            inherited = env.get("PYTHONPATH", "")
            env["PYTHONPATH"] = str(candidate_src) + (_pathsep + inherited if inherited else "")
        # NF-2026-03005: the timeout extends once when host load exceeds the
        # core count (recorded in the receipt) before the child is killed.
        completed = timeout_settings.run_load_aware(
            argv,
            cwd=cwd,
            env=env,
            timeout_seconds=timeout_seconds,
            receipt=execution_receipt,
        )
    except FileNotFoundError:
        return STATUS_NOT_AVAILABLE, "", "command_not_found", time.monotonic() - start
    except subprocess.TimeoutExpired as exc:
        # NF-2026-01986: keep a bounded tail of what the child printed before
        # the deadline so the summary names what ran last; status stays failed.
        elapsed = time.monotonic() - start
        stdout_tail = _timeout_stream_tail(exc.stdout)
        stderr_tail = _timeout_stream_tail(exc.stderr)
        marker = f"timeout after {elapsed:.1f}s (limit {timeout_seconds}s)"
        stderr_text = f"{stderr_tail}\n{marker}" if stderr_tail else marker
        if execution_receipt is not None:
            # NF-2026-02549: typed timeout signal for the declared-check caller.
            execution_receipt["timeout_line"] = marker
        return STATUS_FAILED, stdout_tail, stderr_text, elapsed
    except OSError:
        return STATUS_NOT_AVAILABLE, "", "process_start_failed", time.monotonic() - start
    finally:
        # NF-2026-01179 / NF-2026-01180: dispose the pytest gate's own short
        # basetemp scratch on every exit (pass, fail, timeout, OSError).
        # NF-2026-02468: a disposal failure is recorded, never raised, so it
        # cannot replace the gate's own verdict (or its in-flight exception).
        if scratch is not None:
            try:
                runtime_temp.dispose_request_temp(scratch, repo=scratch_repo)
            except (runtime_temp.RuntimeTempError, OSError) as dispose_exc:
                if execution_receipt is not None:
                    execution_receipt["scratch_dispose_error"] = (
                        f"{type(dispose_exc).__name__}:{scratch.name}"
                    )
    duration = time.monotonic() - start
    status = STATUS_PASSED if completed.returncode == 0 else STATUS_FAILED
    return status, completed.stdout, completed.stderr, duration


def _declared_check_isolation(execution_receipt: Mapping[str, Any]) -> str:
    """The receipt's isolation; anything but a sandboxed run is host_unsandboxed."""

    if execution_receipt.get("execution_isolation") == DECLARED_CHECK_SANDBOXED:
        return DECLARED_CHECK_SANDBOXED
    return HOST_UNSANDBOXED


def _sandbox_row_stream(row: Mapping[str, Any], name: str) -> str:
    """One stream of a ``run_validations`` row from its bounded head and tail."""

    head = str(row.get(f"{name}_head") or "")
    tail = str(row.get(f"{name}_tail") or "")
    if not tail or head == tail:
        return head
    if row.get(f"{name}_truncated"):
        return f"{head}\n...[truncated]...\n{tail}"
    # Untruncated: one stream of at most 8192 chars, so head and tail overlap.
    for overlap in range(min(len(head), len(tail)), 0, -1):
        if head.endswith(tail[:overlap]):
            return head + tail[overlap:]
    return head + tail


def _run_in_validation_sandbox(
    sandbox_workspace: Any,
    argv: Sequence[str],
    *,
    cwd: Path,
    timeout_seconds: int,
) -> tuple[tuple[str, str, str, float], str, str]:
    """Run one declared argv through ``worker_workspace.run_validations``.

    NF-2026-02804: the same validation sandbox the declared validation uses.
    Returns ``(result, timeout_line, unavailable)``. A non-empty
    ``unavailable`` names why the sandbox could not run the command at all;
    the caller then runs it on the host and marks the row host_unsandboxed. A
    command the sandbox ran and that failed or timed out is FAILED, never
    unavailable, so a broken candidate is never retried outside the sandbox.
    """

    # Lazy: worker_workspace is heavy, and importing this module stays inert.
    from . import worker_workspace

    start = time.monotonic()

    def unavailable(reason: str) -> tuple[tuple[str, str, str, float], str, str]:
        bounded = reason[:300]
        return (STATUS_NOT_AVAILABLE, "", bounded, time.monotonic() - start), "", bounded

    workspace_path = getattr(sandbox_workspace, "path", None)
    try:
        same_tree = workspace_path is not None and (
            Path(workspace_path).resolve() == Path(cwd).resolve()
        )
    except OSError:
        same_tree = False
    if not same_tree:
        return unavailable("sandbox_workspace_is_not_the_check_cwd")
    command_text = shlex.join(list(argv))
    try:
        representable = worker_workspace.validation_argv(command_text) == list(argv)
    except worker_workspace.WorkspaceError:
        representable = False
    if not representable:
        return unavailable("sandbox_command_not_representable")
    # The caller (_run_declared_command_slotted) already holds this command's
    # host heavy slot; the undecorated runner keeps it from queuing for a second.
    runner = worker_workspace.run_validations
    runner = getattr(runner, "__wrapped__", runner)
    try:
        rows = runner(sandbox_workspace, [command_text], timeout_seconds=timeout_seconds)
    except worker_workspace.ValidationEnvironmentBlocked as exc:
        if not getattr(exc, "results", None):
            # Nothing ran yet: the sandbox itself is unusable here.
            return unavailable(f"sandbox_environment_blocked:{exc}")
        # The candidate ran in the sandbox and hit a restriction. Fail closed:
        # never a host rerun, so no candidate can opt out of the sandbox.
        blocked = f"sandbox_environment_blocked:{exc}"[:300]
        return (STATUS_NOT_AVAILABLE, "", blocked, time.monotonic() - start), "", ""
    except worker_workspace.ValidationRunError as exc:
        rows = exc.results
    except worker_workspace.WorkspaceError as exc:
        return unavailable(f"sandbox_unavailable:{exc}")
    elapsed = time.monotonic() - start
    if len(rows) != 1 or not isinstance(rows[0], Mapping):
        # Fail closed: no single row is no evidence of a pass.
        return (STATUS_FAILED, "", f"sandbox_row_count:{len(rows)}", elapsed), "", ""
    row = rows[0]
    duration = row.get("duration_seconds")
    if isinstance(duration, bool) or not isinstance(duration, (int, float)):
        duration = elapsed
    stdout = _sandbox_row_stream(row, "stdout")
    stderr = _sandbox_row_stream(row, "stderr")
    if row.get("timed_out"):
        marker = f"timeout after {float(duration):.1f}s (limit {timeout_seconds}s)"
        stderr = f"{stderr}\n{marker}" if stderr else marker
        return (STATUS_FAILED, stdout, stderr, float(duration)), marker, ""
    returncode = row.get("returncode")
    status = (
        STATUS_PASSED
        if returncode == 0 and not isinstance(returncode, bool)
        else STATUS_FAILED
    )
    return (status, stdout, stderr, float(duration)), "", ""


def declared_check_descriptors(
    repo_root: Path | str,
    *,
    changed_paths: Iterable[str] | None = None,
) -> list[EvidenceCheck]:
    """Validated, read-only descriptors for repo-declared checks.

    Loads and validates .aiworkhub/quality.json (fail-closed on malformed
    config, same as run_declared_checks) but never executes a command --
    every descriptor is reported as ``skipped`` with the declared argv
    preserved for display. Only aiworkhub_quality_run_checks/
    run_declared_checks may actually invoke subprocess.run.
    """

    root = Path(repo_root)
    config = load_repo_config(root)
    affected = tuple(sorted(str(p) for p in (changed_paths or ())))
    results: list[EvidenceCheck] = []
    for entry in config.get("checks", []):
        command = tuple(str(part) for part in entry["command"])
        results.append(
            EvidenceCheck(
                check_id=str(entry["id"]),
                kind=str(entry["kind"]),
                status=STATUS_SKIPPED,
                command=command,
                affected_paths=affected,
                summary="declared, not executed (read-only evidence packet)",
                provenance=f"repo_config:{CONFIG_RELATIVE_PATH}:declared_only",
            )
        )
    return results


# ---------------------------------------------------------------------------
# NF-2026-02794: digest-keyed reuse of PASSED declared checks, and the host
# heavy slot every executed declared command holds.
#
# review_ready, the accept union gate and the accept final fold each ran every
# whole-project declared check, so one card paid for it three times. A passed
# result is reused only when the check identity (the whole config entry, its
# effective timeout, the interpreter and the toolchain root) AND the content
# identity of the tree it runs in (every tracked and untracked, non-ignored
# path with its bytes, taken after the sparse fill) are both unchanged. Fail
# closed: a miss, an unreadable or mismatched entry, an identity probe that
# errors or exceeds its bound, and a failed or timed-out result all run the
# command; only a passed result is ever stored. The cache lives under
# ``toolchain_root``, else ``policy_root``; with neither there is no reuse and
# nothing is written.
# ---------------------------------------------------------------------------
DECLARED_CHECK_REUSE_SCHEMA_ID = "aiworkhub.declared_check_reuse.v1"
# NF-2026-02804: where a declared check's candidate code executed. Only a
# DECLARED_CHECK_SANDBOXED row is written to, or read back from, the reuse cache.
DECLARED_CHECK_SANDBOXED = "validation_sandbox"
HOST_UNSANDBOXED = "host_unsandboxed"
DECLARED_CHECK_REUSE_DIR_PARTS = (".aiworkhub", "runtime", "declared-check-reuse")
DECLARED_CHECK_REUSE_MAX_ENTRIES = 256
DECLARED_CHECK_REUSE_TTL_SECONDS = 6 * 60 * 60
DECLARED_CHECK_REUSE_MAX_ENTRY_BYTES = 1024 * 1024
DECLARED_CHECK_TREE_MAX_FILES = 200_000
DECLARED_CHECK_TREE_MAX_BYTES = 4 * 1024 ** 3
# The reuse cache (and every other runtime artifact) never counts as tree content.
_DECLARED_CHECK_TREE_EXCLUDED_PREFIX = ".aiworkhub/runtime/"
_DECLARED_CHECK_HASH_CHUNK_BYTES = 1024 * 1024
_DECLARED_CHECK_REUSE_STATS_LOCK = threading.Lock()
_DECLARED_CHECK_REUSE_STATS: dict[str, int] = {
    "hit": 0,
    "miss": 0,
    "unavailable": 0,
    "stored": 0,
    "store_failed": 0,
    "evicted": 0,
}


class DeclaredCheckTreeIdentityError(RuntimeError):
    """The content identity of a validation tree could not be established."""


def declared_check_reuse_stats() -> dict[str, int]:
    """This process's declared-check reuse counters (the measured hit rate)."""

    with _DECLARED_CHECK_REUSE_STATS_LOCK:
        return dict(_DECLARED_CHECK_REUSE_STATS)


def _count_declared_check_reuse(event: str, amount: int = 1) -> None:
    with _DECLARED_CHECK_REUSE_STATS_LOCK:
        _DECLARED_CHECK_REUSE_STATS[event] = _DECLARED_CHECK_REUSE_STATS.get(event, 0) + amount


def _declared_check_cache_dir(
    cache_root: Path | str | None, validation_root: Path
) -> Path | None:
    """The reuse directory under ``cache_root``, or ``None`` (no reuse).

    Refused -- never guessed -- without a cache root, when either root cannot
    be resolved, when the directory would resolve outside its root, or when it
    would land inside the validation tree (a sealed review worktree must not
    gain files).
    """

    if cache_root is None:
        return None
    try:
        base = Path(cache_root).resolve(strict=True)
        tree = validation_root.resolve(strict=True)
        directory = base.joinpath(*DECLARED_CHECK_REUSE_DIR_PARTS).resolve(strict=False)
    except (OSError, RuntimeError):
        return None
    if base not in directory.parents:
        return None
    if directory == tree or tree in directory.parents:
        return None
    return directory


class _TreeByteBudget:
    """Bytes an identity probe may read, shared by its hashing threads."""

    def __init__(self, limit: int) -> None:
        self._limit = limit
        self._used = 0
        self._lock = threading.Lock()

    def charge(self, size: int) -> None:
        with self._lock:
            self._used += size
            if self._used > self._limit:
                raise DeclaredCheckTreeIdentityError(f"tree_bytes_exceed_limit:{self._limit}")


def _declared_check_member_digest(root: Path, relative: str, budget: _TreeByteBudget) -> str:
    """One listed path's content token: ``absent``, ``link:<sha>`` or ``<mode>:<sha>``."""

    path = root / relative
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        return "absent"
    if stat.S_ISLNK(info.st_mode):
        return "link:" + hashlib.sha256(os.fsencode(os.readlink(path))).hexdigest()
    if not stat.S_ISREG(info.st_mode):
        # A nested repository or a special file: its content is not hashed
        # here, so the tree's identity is unknown rather than partial.
        raise DeclaredCheckTreeIdentityError(f"tree_member_not_regular:{relative[:200]}")
    budget.charge(info.st_size)
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        while chunk := handle.read(_DECLARED_CHECK_HASH_CHUNK_BYTES):
            digest.update(chunk)
    mode = "x" if info.st_mode & stat.S_IXUSR else "f"
    return f"{mode}:{digest.hexdigest()}"


def declared_check_tree_identity(root: Path) -> str:
    """``sha256:<hex>`` over every tracked and untracked, non-ignored path of ``root``.

    Each path contributes its name and its bytes (a missing tracked path and a
    symlink's target text are distinct members), so one changed byte, one new
    untracked file or one deletion changes the identity. The root's location
    and commit are deliberately not part of it: the same bytes in another
    worktree are the same tree. Raises :class:`DeclaredCheckTreeIdentityError`
    when git cannot list the tree, when ``root`` is not its own git toplevel
    (an ignored directory inside some enclosing repository would otherwise
    list as empty, so every such tree would share one identity), or when the
    tree exceeds its file or byte bound.
    """

    toplevel, error = _sparse_fill_git(
        root, ["rev-parse", "--show-toplevel"], label="declared_check_tree_toplevel"
    )
    if toplevel is None:
        raise DeclaredCheckTreeIdentityError(error)
    if toplevel.returncode != 0:
        raise DeclaredCheckTreeIdentityError(
            f"declared_check_tree_toplevel_exit:{toplevel.returncode}"
        )
    try:
        is_toplevel = (
            Path(os.fsdecode(toplevel.stdout.strip())).resolve(strict=True)
            == root.resolve(strict=True)
        )
    except (OSError, RuntimeError, ValueError) as exc:
        raise DeclaredCheckTreeIdentityError(
            f"declared_check_tree_toplevel_unresolved:{type(exc).__name__}"
        ) from exc
    if not is_toplevel:
        raise DeclaredCheckTreeIdentityError("declared_check_tree_not_git_toplevel")
    completed, error = _sparse_fill_git(
        root,
        ["ls-files", "-z", "--cached", "--others", "--exclude-standard"],
        label="declared_check_tree_ls_files",
    )
    if completed is None:
        raise DeclaredCheckTreeIdentityError(error)
    if completed.returncode != 0:
        raise DeclaredCheckTreeIdentityError(
            f"declared_check_tree_ls_files_exit:{completed.returncode}"
        )
    names = sorted({
        name
        for name in (os.fsdecode(raw) for raw in completed.stdout.split(b"\0") if raw)
        if not name.startswith(_DECLARED_CHECK_TREE_EXCLUDED_PREFIX)
    })
    if len(names) > DECLARED_CHECK_TREE_MAX_FILES:
        raise DeclaredCheckTreeIdentityError(
            f"tree_files_exceed_limit:{DECLARED_CHECK_TREE_MAX_FILES}"
        )
    budget = _TreeByteBudget(DECLARED_CHECK_TREE_MAX_BYTES)
    capacity = parallelism.get_cpu_capacity()
    workers, _selection = parallelism.compute_worker_count(
        candidate_count=len(names), reserve=max(1, capacity // 4)
    )
    with parallelism.worker_pool_scope(), ThreadPoolExecutor(
        max_workers=max(1, workers)
    ) as pool:
        members = list(pool.map(
            lambda name: _declared_check_member_digest(root, name, budget), names
        ))
    digest = hashlib.sha256(DECLARED_CHECK_REUSE_SCHEMA_ID.encode("ascii"))
    for name, member in zip(names, members):
        digest.update(
            b"\0" + name.encode("utf-8", "surrogateescape") + b"\0" + member.encode("ascii")
        )
    return f"sha256:{digest.hexdigest()}"


def _declared_check_reuse_key(
    entry: Mapping[str, Any],
    timeout_seconds: int,
    toolchain_root: Path,
    tree_identity: str,
) -> str:
    """sha256 of the check identity bound to the tree identity it runs in."""

    check_identity = json.dumps(
        {
            "schema_id": DECLARED_CHECK_REUSE_SCHEMA_ID,
            "entry": entry,
            "timeout_seconds": timeout_seconds,
            "python": sys.executable,
            "python_version": sys.version,
            "toolchain_root": str(toolchain_root),
        },
        sort_keys=True,
        separators=(",", ":"),
        default=lambda value: dict(value) if isinstance(value, Mapping) else str(value),
    )
    return hashlib.sha256(
        f"{check_identity}\0{tree_identity}".encode("utf-8", "surrogateescape")
    ).hexdigest()


def _load_declared_check_reuse(
    directory: Path, key: str, tree_identity: str
) -> dict[str, Any] | None:
    """The stored PASSED result for ``key``, or ``None`` on any doubt."""

    path = directory / f"{key}.json"
    try:
        if path.stat().st_size > DECLARED_CHECK_REUSE_MAX_ENTRY_BYTES:
            return None
        record = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(record, dict):
        return None
    if record.get("execution_isolation") != DECLARED_CHECK_SANDBOXED:
        # NF-2026-02804: a record written unsandboxed (or before the mark
        # existed) never stands for a run; the check executes again.
        _count_declared_check_reuse("refused_unsandboxed")
        return None
    executed = record.get("executed_command")
    duration = record.get("duration_seconds")
    stored_at = record.get("stored_at")
    if (
        record.get("schema_id") != DECLARED_CHECK_REUSE_SCHEMA_ID
        or record.get("key") != key
        or record.get("tree_identity") != tree_identity
        or record.get("status") != STATUS_PASSED
        or record.get("timed_out") is not False
        or not isinstance(record.get("summary"), str)
        or not isinstance(record.get("command_resolution"), str)
        or not isinstance(executed, list)
        or not all(isinstance(part, str) for part in executed)
        or isinstance(duration, bool)
        or not isinstance(duration, (int, float))
        or not math.isfinite(duration)
        or isinstance(stored_at, bool)
        or not isinstance(stored_at, (int, float))
        or not 0 <= time.time() - stored_at <= DECLARED_CHECK_REUSE_TTL_SECONDS
    ):
        return None
    return record


def _unlink_reuse_entry(path: Path) -> int:
    try:
        path.unlink()
    except OSError:
        return 0
    return 1


def _evict_declared_check_reuse(directory: Path) -> None:
    """Drop expired entries and stale temporaries, then the oldest beyond the cap."""

    try:
        candidates = list(directory.iterdir())
    except OSError:
        return
    now = time.time()
    entries: list[tuple[float, str, Path]] = []
    evicted = 0
    for path in candidates:
        try:
            info = path.lstat()
        except OSError:
            continue
        if not stat.S_ISREG(info.st_mode):
            continue
        if now - info.st_mtime > DECLARED_CHECK_REUSE_TTL_SECONDS:
            evicted += _unlink_reuse_entry(path)
        elif path.suffix == ".json" and not path.name.startswith("."):
            entries.append((info.st_mtime, path.name, path))
    entries.sort(key=lambda item: (item[0], item[1]))
    overflow = max(0, len(entries) - DECLARED_CHECK_REUSE_MAX_ENTRIES)
    for _modified, _name, path in entries[:overflow]:
        evicted += _unlink_reuse_entry(path)
    if evicted:
        _count_declared_check_reuse("evicted", evicted)


def _store_declared_check_reuse(
    directory: Path, key: str, tree_identity: str, check: EvidenceCheck
) -> None:
    """Record one PASSED, not timed-out result; a failed write only loses reuse."""

    if (
        check.status != STATUS_PASSED
        or check.timed_out
        or check.execution_isolation != DECLARED_CHECK_SANDBOXED
    ):
        return
    record = {
        "schema_id": DECLARED_CHECK_REUSE_SCHEMA_ID,
        "key": key,
        "tree_identity": tree_identity,
        "check_id": check.check_id,
        "status": check.status,
        "timed_out": False,
        # NF-2026-02804: the read side refuses any record without this mark.
        "execution_isolation": DECLARED_CHECK_SANDBOXED,
        "summary": _bounded_summary(check.summary, status=check.status),
        "executed_command": list(check.executed_command),
        "command_resolution": check.command_resolution,
        "duration_seconds": round(float(check.duration_seconds), 6),
        "stored_at": time.time(),
    }
    temporary = directory / f".{key}.{os.getpid()}.{threading.get_ident()}.tmp"
    try:
        directory.mkdir(parents=True, exist_ok=True)
        temporary.write_text(json.dumps(record, sort_keys=True), encoding="utf-8")
        platform_io.atomic_replace(temporary, directory / f"{key}.json")
    except OSError:
        _count_declared_check_reuse("store_failed")
        _unlink_reuse_entry(temporary)
        return
    _count_declared_check_reuse("stored")
    _evict_declared_check_reuse(directory)


def _declared_command_slot_text(command: Sequence[str]) -> str:
    """The declared argv as the shell-free text ``host_heavy_slots`` classifies.

    ``{python}`` reads as ``python`` so ``{python} -m ruff`` stays light; every
    other token is quoted as-is, so an unknown program is heavy.
    """

    return shlex.join("python" if part == "{python}" else part for part in command)


def _run_declared_command_slotted(commands: list[str], **kwargs: Any) -> list[dict[str, Any]]:
    """:func:`_run_declared_command_in_slot` under ``host_heavy_slots.slotted``.

    NF-2026-02876: the wrapper is built per call rather than by an import-time
    decorator, so importing this module (reached by ``import aiworkhub.server``)
    does not execute ``host_heavy_slots``. ``slotted`` keeps no state outside
    its closure and reads the slot module's globals at call time, so the
    behaviour and every monkeypatch seam are unchanged.
    """

    slotted = host_heavy_slots.slotted(
        DEFAULT_COMMAND_TIMEOUT_SECONDS, commands_arg=(0, "commands")
    )
    return slotted(_run_declared_command_in_slot)(commands, **kwargs)


def _run_declared_command_in_slot(
    commands: list[str],
    *,
    timeout_seconds: int,
    command: tuple[str, ...],
    cwd: Path,
    execution_receipt: dict[str, Any],
    toolchain_root: Path,
    outcome: list[tuple[str, str, str, float]],
    sandbox_workspace: Any = None,
) -> list[dict[str, Any]]:
    """Run one declared command holding a host heavy slot (NF-2026-02794).

    ``host_heavy_slots.slotted`` waits at the caller's priority class (its
    context variable) for at most ``timeout_seconds``, takes no slot when
    ``commands`` is light, and stamps ``host_slot_wait`` /
    ``host_slot_wait_seconds`` onto the returned execution receipt. The wait is
    never part of the command's own duration.
    """

    del commands  # classified by the decorator only
    outcome.append(_run_command_array(
        command,
        cwd=cwd,
        timeout_seconds=timeout_seconds,
        execution_receipt=execution_receipt,
        toolchain_root=toolchain_root,
        sandbox_workspace=sandbox_workspace,
    ))
    return [execution_receipt]


def run_declared_checks(
    repo_root: Path | str,
    *,
    changed_paths: Iterable[str] | None = None,
    timeout_seconds: int | None = None,
    effective_risk_tier: str = RISK_LOW,
    policy_root: Path | str | None = None,
    toolchain_root: Path | str | None = None,
    sandbox_workspace: Any = None,
) -> list[EvidenceCheck]:
    """Execute repo-local declared quality/security commands for one task delta.

    Fails closed (raises MalformedConfigError) on a malformed config instead
    of silently skipping or partially running it. Commands only ever run as
    argv arrays -- never a shell string.

    ``policy_root`` names where the CONFIG comes from; ``toolchain_root``
    names the canonical toolchain (NF-2026-02284). When it is set and differs
    from the validation tree, canonical scripts/src/tests files the sparse
    tree lacks -- and the candidate did not change or delete -- are filled in
    before any check runs, so checks see canonical + candidate bytes. Without
    an explicit toolchain root nothing is filled and the policy root, then the
    validation tree, supplies the pytest entrypoint.
    """

    root = Path(repo_root)
    if timeout_seconds is None:
        # NF-2026-03005: the repository's validation_seconds setting; a missing
        # or invalid setting is the original 300 s default.
        timeout_seconds = int(timeout_settings.setting_seconds(
            policy_root if policy_root is not None else root,
            timeout_settings.VALIDATION_KEY,
            DEFAULT_COMMAND_TIMEOUT_SECONDS,
        ))
    # The coordinator may supply canonical policy for an omitted sparse input;
    # commands and generated reports still belong to the validation tree.
    config = load_repo_config(policy_root if policy_root is not None else root)
    command_toolchain_root = Path(
        toolchain_root if toolchain_root is not None
        else policy_root if policy_root is not None
        else root
    )
    if effective_risk_tier not in _RISK_RANK:
        raise MalformedConfigError(
            f"unknown effective risk tier: {effective_risk_tier!r}"
        )
    affected = tuple(sorted(str(p) for p in (changed_paths or ())))
    sparse_fill = _fill_sparse_toolchain_inputs(root, toolchain_root, affected)
    fill_provenance = (
        f":sparse_inputs_filled={len(sparse_fill.filled)}"
        + (f":sparse_inputs_refused={sparse_fill.refused}"
           if sparse_fill.refused else "")
        + (f":sparse_inputs_fill_error={sparse_fill.error}"
           if sparse_fill.error else "")
        if toolchain_root is not None
        else ""
    )
    if sparse_fill.error == SPARSE_FILL_HEAD_MOVED_ERROR:
        # NF-2026-02589 fail closed: no single snapshot held still for a whole
        # fill, so no check may run against a tree of unknown provenance. The
        # fill already removed itself, leaving the validation tree unchanged.
        return [EvidenceCheck(
            check_id="builtin:sparse_fill_snapshot",
            kind="build",
            status=STATUS_FAILED,
            command=(),
            affected_paths=affected,
            summary=(
                "sparse fill snapshot moved during every fill attempt: "
                f"{sparse_fill.error}"
            ),
            provenance=f"builtin:sparse_fill_snapshot:cwd={root}{fill_provenance}",
            error=sparse_fill.error,
        )]
    results: list[EvidenceCheck] = []
    cleanup_error: OSError | None = None
    # NF-2026-02794: a passed result is reused only with an explicit toolchain
    # (else policy) root to hold the cache, and never over a refused or errored
    # fill whose tree is not the one the stored result was measured on.
    reuse_dir = (
        None if sparse_fill.refused or sparse_fill.error
        else _declared_check_cache_dir(
            toolchain_root if toolchain_root is not None else policy_root, root
        )
    )
    tree_identity: str | None = None
    base_provenance = (
        f"repo_config:{CONFIG_RELATIVE_PATH}:cwd={root}:"
        f"source_root={root / 'src'}{fill_provenance}"
    )
    # NF-2026-02294: the fill exists only for the checks' lifetime. The
    # validation tree is the retained, hash-sealed review worktree, so what the
    # fill created is removed whether the commands pass, fail, time out or raise.
    try:
        for entry in config.get("checks", []):
            check_id = str(entry["id"])
            kind = str(entry["kind"])
            command = tuple(str(part) for part in entry["command"])
            applies, skip_reason = _declared_check_applicability(
                entry,
                changed_paths=affected,
                effective_risk_tier=effective_risk_tier,
            )
            if not applies:
                results.append(EvidenceCheck(
                    check_id=check_id,
                    kind=kind,
                    status=STATUS_SKIPPED,
                    command=command,
                    affected_paths=affected,
                    summary=skip_reason,
                    provenance=f"repo_config:{CONFIG_RELATIVE_PATH}:applicability",
                ))
                continue
            execution_receipt: dict[str, Any] = {
                "sparse_inputs_filled": len(sparse_fill.filled),
                "sparse_inputs_refused": sparse_fill.refused,
                "sparse_inputs_fill_error": sparse_fill.error,
                # NF-2026-02589: '<source>:<oid>' every filled byte came from.
                "sparse_inputs_snapshot": sparse_fill.snapshot,
            }
            # NF-2026-02549: an entry's own ``timeout_seconds`` (validated to
            # 1..3600) replaces the call-level default for that check only.
            entry_timeout = entry.get("timeout_seconds")
            check_timeout = (
                entry_timeout
                if isinstance(entry_timeout, int) and not isinstance(entry_timeout, bool)
                else timeout_seconds
            )
            # NF-2026-02794: a report-producing check never reuses (its report
            # file would be missing from a fresh tree). Unknown identity runs.
            reuse_key = ""
            key_tree_identity = ""
            if reuse_dir is not None and not isinstance(entry.get("report"), Mapping):
                if tree_identity is None:
                    try:
                        tree_identity = declared_check_tree_identity(root)
                    except Exception:  # noqa: BLE001 - unknown identity runs the command
                        _count_declared_check_reuse("unavailable")
                if tree_identity is not None:
                    key_tree_identity = tree_identity
                    reuse_key = _declared_check_reuse_key(
                        entry, check_timeout, command_toolchain_root, tree_identity
                    )
                    record = _load_declared_check_reuse(reuse_dir, reuse_key, tree_identity)
                    if record is not None:
                        _count_declared_check_reuse("hit")
                        results.append(EvidenceCheck(
                            check_id=check_id,
                            kind=kind,
                            status=STATUS_PASSED,
                            command=command,
                            executed_command=tuple(record["executed_command"]),
                            command_resolution=record["command_resolution"],
                            affected_paths=affected,
                            summary=record["summary"],
                            provenance=(
                                f"{base_provenance}:declared_check_reuse=hit"
                                f":source_tree_identity={tree_identity}"
                                f":source_duration_seconds={record['duration_seconds']:.3f}"
                            ),
                            execution_isolation=DECLARED_CHECK_SANDBOXED,
                        ))
                        continue
                    _count_declared_check_reuse("miss")
            outcome: list[tuple[str, str, str, float]] = []
            _run_declared_command_slotted(
                [_declared_command_slot_text(command)],
                timeout_seconds=check_timeout,
                command=command,
                cwd=root,
                execution_receipt=execution_receipt,
                toolchain_root=command_toolchain_root,
                outcome=outcome,
                sandbox_workspace=sandbox_workspace,
            )
            status, stdout, stderr, duration = outcome[0]
            # The command may have written into the tree: the next check re-probes.
            tree_identity = None
            timeout_line = str(execution_receipt.get("timeout_line") or "")
            timed_out = bool(timeout_line) and status == STATUS_FAILED
            summary = f"stdout:\n{stdout}\nstderr:\n{stderr}".strip()
            if timed_out:
                # The timeout line leads and the rest is bounded to what is
                # left, so the later head/tail/failure-block bounding can never
                # cut the line that names the cause away.
                rest = summary.replace(timeout_line, "").rstrip()
                summary = (
                    timeout_line
                    + "\n"
                    + _bounded_summary(
                        rest,
                        status=STATUS_FAILED,
                        limit=max(1, MAX_SUMMARY_CHARS - len(timeout_line) - 1),
                    )
                )
            slot_wait = execution_receipt.get("host_slot_wait")
            slot_wait_seconds = execution_receipt.get("host_slot_wait_seconds")
            executed = EvidenceCheck(
                check_id=check_id,
                kind=kind,
                status=status,
                command=command,
                executed_command=tuple(execution_receipt.get("executed_command") or ()),
                command_resolution=str(
                    execution_receipt.get("command_resolution") or "declared"
                ),
                duration_seconds=duration,
                affected_paths=affected,
                summary=summary,
                provenance=base_provenance + (
                    # NF-2026-03005: the one load-aware extension is recorded.
                    ":timeout_extended_once_under_load"
                    if execution_receipt.get("timeout_extension") else ""
                ),
                error=(
                    timeout_line if timed_out
                    else "" if status != STATUS_NOT_AVAILABLE
                    else stderr
                ),
                timed_out=timed_out,
                failure_class=FAILURE_CLASS_TIMEOUT if timed_out else "",
                host_slot_wait=(
                    tuple(sorted(slot_wait.items())) if isinstance(slot_wait, Mapping) else ()
                ),
                host_slot_wait_seconds=(
                    float(slot_wait_seconds)
                    if isinstance(slot_wait_seconds, (int, float))
                    and not isinstance(slot_wait_seconds, bool)
                    else None
                ),
                execution_isolation=_declared_check_isolation(execution_receipt),
            )
            results.append(executed)
            # NF-2026-02804: only a result measured inside the validation
            # sandbox may stand for a later run; a host_unsandboxed row never.
            if (
                reuse_dir is not None and reuse_key and status == STATUS_PASSED
                and not timed_out
                and executed.execution_isolation == DECLARED_CHECK_SANDBOXED
            ):
                _store_declared_check_reuse(reuse_dir, reuse_key, key_tree_identity, executed)
            if isinstance(entry.get("report"), Mapping):
                results.append(
                    _adapt_declared_report(root, entry, affected_paths=affected)
                )
    finally:
        # Cleanup must not raise out of the finally block: that would discard
        # the collected results and mask the commands' own exception.
        try:
            _remove_sparse_fill(root, sparse_fill)
        except OSError as exc:
            cleanup_error = exc
    if cleanup_error is not None:
        # Fail closed: a sealed tree that kept fill residue must not pass.
        results.append(EvidenceCheck(
            check_id="builtin:sparse_fill_cleanup",
            kind="build",
            status=STATUS_FAILED,
            command=(),
            affected_paths=affected,
            summary=f"sparse fill residue left in validation tree: {cleanup_error}",
            provenance=f"builtin:sparse_fill_cleanup:cwd={root}",
            error=str(cleanup_error),
        ))
    return results


def _adapt_declared_report(
    repo_root: Path,
    entry: Mapping[str, Any],
    *,
    affected_paths: tuple[str, ...],
) -> EvidenceCheck:
    """Normalize one bounded report produced by a declared exact command."""

    check_id = f"{entry['id']}:report"
    declared_kind = str(entry["kind"])
    report = entry["report"]
    assert isinstance(report, Mapping)
    relative = str(report["path"]).strip().replace("\\", "/")
    report_format = str(report["format"])
    raw_candidate = repo_root / relative
    candidate = raw_candidate.resolve(strict=False)
    if candidate != repo_root and repo_root not in candidate.parents:
        return EvidenceCheck(
            check_id=check_id,
            kind=declared_kind,
            status=STATUS_FAILED,
            affected_paths=affected_paths,
            summary="normalized report path escapes repository",
            provenance=f"adapter:{report_format}:{relative}",
            error="report_path_escape",
        )
    try:
        if raw_candidate.is_symlink():
            return EvidenceCheck(
                check_id=check_id,
                kind=declared_kind,
                status=STATUS_FAILED,
                affected_paths=affected_paths,
                summary=f"normalized report must not be a symlink: {relative}",
                provenance=f"adapter:{report_format}:{relative}",
                error="report_symlink_forbidden",
            )
        if not candidate.is_file():
            raise FileNotFoundError(relative)
        size = candidate.stat().st_size
        if size > MAX_NORMALIZED_REPORT_BYTES:
            return EvidenceCheck(
                check_id=check_id,
                kind=declared_kind,
                status=STATUS_FAILED,
                affected_paths=affected_paths,
                summary=(
                    f"normalized report too large: {size}>"
                    f"{MAX_NORMALIZED_REPORT_BYTES}"
                ),
                provenance=f"adapter:{report_format}:{relative}",
                error="report_too_large",
            )
        text = candidate.read_text(encoding="utf-8")
    except (OSError, UnicodeError) as exc:
        return EvidenceCheck(
            check_id=check_id,
            kind=declared_kind,
            status=STATUS_NOT_AVAILABLE,
            affected_paths=affected_paths,
            summary=f"normalized report unavailable: {relative}",
            provenance=f"adapter:{report_format}:{relative}",
            error=type(exc).__name__,
        )

    try:
        if report_format == "junit_xml":
            adapted = adapt_junit_xml(check_id, text)
        else:
            document = json.loads(text)
            if report_format == "sarif":
                adapted = adapt_sarif(check_id, document)
            elif report_format == "coverage_json":
                adapted = adapt_coverage_summary(
                    check_id,
                    document,
                    min_percent=float(report.get("min_percent") or 0.0),
                )
            elif report_format == "benchmark_json":
                adapted = adapt_benchmark_json(check_id, document)
            else:
                findings = (
                    document.get("findings")
                    if isinstance(document, Mapping)
                    else document
                )
                if not isinstance(findings, list):
                    raise ValueError("AI reviewer report must contain a findings array")
                adapted = adapt_ai_reviewer_findings(check_id, findings)
    except (json.JSONDecodeError, TypeError, ValueError) as exc:
        return EvidenceCheck(
            check_id=check_id,
            kind=declared_kind,
            status=STATUS_FAILED,
            affected_paths=affected_paths,
            summary=f"malformed {report_format} report: {exc}",
            provenance=f"adapter:{report_format}:{relative}",
            error=str(exc),
        )
    return EvidenceCheck(
        check_id=adapted.check_id,
        kind=adapted.kind,
        status=adapted.status,
        command=tuple(str(part) for part in entry["command"]),
        duration_seconds=adapted.duration_seconds,
        affected_paths=adapted.affected_paths or affected_paths,
        summary=adapted.summary,
        provenance=f"{adapted.provenance}:{relative}",
        error=adapted.error,
    )


_JSX_DIALECT_PACKAGES = frozenset({"react", "react-scripts"})


def _is_jsx_dialect(root: Path, candidate: Path, *, timeout_seconds: int) -> bool:
    """True when the nearest package.json up to ``root`` lists React.

    Worker worktrees are sparse, so a manifest absent on disk is read from
    ``git show HEAD:<relpath>``. A missing, unreadable or invalid nearest
    manifest means plain JavaScript (``node --check``), never JSX.
    """
    in_git = (root / ".git").exists()
    directory = candidate.parent
    while directory == root or root in directory.parents:
        manifest = directory / "package.json"
        text: str | None = None
        if manifest.is_file():
            try:
                text = manifest.read_text(encoding="utf-8-sig")
            except (OSError, UnicodeError):
                return False
        elif in_git:
            # Bytes output decoded as UTF-8 explicitly: text=True would use the
            # locale codec (cp1252 on Windows) and mis-decode or raise.
            try:
                shown = subprocess.run(
                    ["git", "show", f"HEAD:{manifest.relative_to(root).as_posix()}"],
                    cwd=root, capture_output=True, timeout=timeout_seconds, shell=False,
                )
                if shown.returncode == 0:
                    text = shown.stdout.decode("utf-8-sig")
            except (OSError, subprocess.TimeoutExpired, UnicodeDecodeError):
                text = None
        if text is not None:
            try:
                data = json.loads(text)
            except json.JSONDecodeError:
                return False
            return isinstance(data, dict) and any(
                isinstance(data.get(section), dict)
                and not _JSX_DIALECT_PACKAGES.isdisjoint(data[section])
                for section in ("dependencies", "devDependencies", "peerDependencies")
            )
        if directory == root:
            break
        directory = directory.parent
    return False


def _tree_sitter_parse(grammar: str, raw: bytes) -> tuple[str, str, str, int | None]:
    """Parse ``raw`` with one tree-sitter grammar.

    Returns (status, summary, error, error_count). ``error_count`` counts ERROR
    and MISSING nodes, or is None when the parser could not run.
    """
    try:
        from importlib import metadata

        from tree_sitter_language_pack import get_parser

        version = metadata.version("tree-sitter-language-pack")
        parser = get_parser(grammar)
    except Exception as exc:  # ImportError, missing grammar or ABI failure
        reason = f"jsx_parser_unavailable:{type(exc).__name__}:{exc}"[:MAX_SUMMARY_CHARS]
        return STATUS_NOT_AVAILABLE, reason, reason, None
    # Keep Parser and Tree referenced for the whole walk: some language-pack
    # builds release native state once either is dropped (see
    # source_graph_semantic.extract_semantic_file).
    try:
        tree = parser.parse(raw)
        node = tree.root_node
    except Exception as exc:  # native parse or ABI failure
        reason = f"jsx_parser_unavailable:{type(exc).__name__}:{exc}"[:MAX_SUMMARY_CHARS]
        return STATUS_NOT_AVAILABLE, reason, reason, None
    label = f"tree-sitter {grammar} (tree-sitter-language-pack {version})"
    if not node.has_error:
        return STATUS_PASSED, f"syntax valid: {label}", "", 0
    root = node
    stack = [node]
    found = None
    while stack:
        node = stack.pop()
        if node.type == "ERROR" or node.is_missing:
            found = node
            break
        stack.extend(reversed([child for child in node.children if child.has_error]))
    # Without an ERROR/MISSING node, anchor on the last popped node: the
    # deepest has_error node, since only has_error children are pushed.
    anchor = found if found is not None else node
    offset = anchor.start_byte
    # Byte offsets, not Point accessors, which are unstable on some builds.
    line = raw.count(b"\n", 0, offset) + 1
    column = offset - (raw.rfind(b"\n", 0, offset) + 1) + 1
    kind = "missing node" if found is not None and found.is_missing else "syntax error"
    error = f"{kind} at line {line}:{column}"
    return STATUS_FAILED, f"{label}: {error}", error, _count_error_nodes(root)


def _count_error_nodes(root) -> int:
    """Count ERROR and MISSING nodes, walking only subtrees that report has_error."""
    count = 0
    stack = [root]
    while stack:
        node = stack.pop()
        if node.type == "ERROR" or node.is_missing:
            count += 1
        stack.extend(child for child in node.children if child.has_error)
    return count


def _tree_sitter_syntax(grammar: str, raw: bytes) -> tuple[str, str, str]:
    """Parse ``raw`` with one tree-sitter grammar. Returns (status, summary, error)."""
    status, summary, error, _error_count = _tree_sitter_parse(grammar, raw)
    return status, summary, error


def _pre_existing_tree_sitter_error(
    grammar: str,
    baseline_file: Path | None,
    summary: str,
    error: str,
    candidate_errors: int | None,
) -> tuple[str, str, str]:
    """Keep a candidate tree-sitter failure unless the baseline proves it pre-existing.

    Passes only when the baseline file parses with the same grammar, also fails,
    and the candidate has no more ERROR/MISSING nodes than the baseline. Every
    other case, including a missing or unreadable baseline, keeps the candidate
    failure (fail closed).
    """
    if not candidate_errors or baseline_file is None:
        return STATUS_FAILED, summary, error
    if baseline_file.is_symlink() or not baseline_file.is_file():
        return STATUS_FAILED, summary, error
    try:
        baseline_raw = baseline_file.read_bytes()
    except OSError:
        return STATUS_FAILED, summary, error
    baseline_status, _baseline_summary, _baseline_error, baseline_errors = _tree_sitter_parse(
        grammar, baseline_raw
    )
    if baseline_status != STATUS_FAILED or baseline_errors is None:
        return STATUS_FAILED, summary, error
    if candidate_errors > baseline_errors:
        return STATUS_FAILED, summary, error
    return STATUS_PASSED, f"pre-existing parser error, unchanged from baseline: {summary}", ""


def run_builtin_static_checks(
    repo_root: Path | str,
    *,
    changed_paths: Iterable[str] | None = None,
    timeout_seconds: int = 60,
    baseline_root: Path | str | None = None,
    policy_root: Path | str | None = None,
) -> list[EvidenceCheck]:
    """Always-available, diff-scoped syntax/static checks.

    This is the deterministic floor beneath optional Semgrep/CodeQL gates.
    It never walks the repository and never downloads a tool or rule pack.
    Only exact changed paths are inspected, capped by ``MAX_AFFECTED_PATHS``;
    the fit-provenance check alone sees every changed path, and reads its
    ``run_json_paths`` from ``policy_root`` when one is given.
    """
    root = Path(repo_root).resolve()
    all_paths = tuple(sorted(dict.fromkeys(str(p) for p in (changed_paths or ()))))
    paths = all_paths[:MAX_AFFECTED_PATHS]
    baseline_base = Path(baseline_root).resolve(strict=False) if baseline_root is not None else None
    checks: list[EvidenceCheck] = []
    for relative in paths:
        candidate = (root / relative).resolve(strict=False)
        if candidate != root and root not in candidate.parents:
            checks.append(EvidenceCheck(
                check_id=f"builtin:path:{relative}", kind="static_analysis", status=STATUS_FAILED,
                affected_paths=(relative,), summary="changed path escapes repository",
                provenance="builtin:exact_changed_path", error="path_escape",
            ))
            continue
        if not candidate.exists():
            # Deleted paths are legitimate changes and have no new source to scan.
            continue
        if candidate.is_symlink() or not candidate.is_file():
            checks.append(EvidenceCheck(
                check_id=f"builtin:path:{relative}", kind="static_analysis", status=STATUS_FAILED,
                affected_paths=(relative,), summary="changed source is not a regular file",
                provenance="builtin:exact_changed_path", error="non_regular_source",
            ))
            continue
        suffix = candidate.suffix.lower()
        started = time.monotonic()
        status = STATUS_PASSED
        error = ""
        summary = "syntax valid"
        command: tuple[str, ...] = ()
        try:
            if suffix == ".py":
                ast.parse(candidate.read_text(encoding="utf-8"), filename=relative)
            elif suffix in {".jsx", ".tsx"} or (
                suffix == ".js"
                and _is_jsx_dialect(root, candidate, timeout_seconds=timeout_seconds)
            ):
                grammar = "tsx" if suffix == ".tsx" else "javascript"
                command = ("tree-sitter", grammar)
                raw = candidate.read_bytes()
                status, summary, error, candidate_errors = _tree_sitter_parse(grammar, raw)
                if status == STATUS_FAILED:
                    baseline_file = None if baseline_base is None else baseline_base / relative
                    status, summary, error = _pre_existing_tree_sitter_error(
                        grammar, baseline_file, summary, error, candidate_errors
                    )
            elif suffix in {".js", ".cjs", ".mjs"}:
                command = ("node", "--check", relative)
                status, stdout, stderr, _duration = _run_command_array(
                    command, cwd=root, timeout_seconds=timeout_seconds
                )
                error = stderr if status != STATUS_PASSED else ""
                summary = (stdout or stderr or "syntax valid").strip()
            elif suffix in {".sh", ".bash"}:
                command = ("bash", "-n", relative)
                status, stdout, stderr, _duration = _run_command_array(
                    command, cwd=root, timeout_seconds=timeout_seconds
                )
                error = stderr if status != STATUS_PASSED else ""
                summary = (stdout or stderr or "syntax valid").strip()
            elif msbuild_project_check.is_project_path(relative):
                command = ("builtin", "msbuild_project_check", relative)
                passed, summary, error = msbuild_project_check.check_project_file(
                    root, relative, timeout_seconds=timeout_seconds
                )
                status = STATUS_PASSED if passed else STATUS_FAILED
            else:
                continue
        except (OSError, UnicodeError, SyntaxError, json.JSONDecodeError) as exc:
            status = STATUS_FAILED
            error = str(exc)
            summary = f"syntax/static parse failed: {exc}"
        checks.append(EvidenceCheck(
            check_id=f"builtin:syntax:{relative}",
            kind="static_analysis",
            status=status,
            command=command,
            duration_seconds=time.monotonic() - started,
            affected_paths=(relative,),
            summary=summary,
            provenance="builtin:diff_scoped_syntax",
            error=error,
        ))
    if not checks:
        checks.append(EvidenceCheck(
            check_id="builtin:syntax:no_supported_changed_paths",
            kind="static_analysis",
            status=STATUS_PASSED,
            affected_paths=paths,
            summary="no changed Python/JavaScript/shell source required syntax parsing",
            provenance="builtin:diff_scoped_syntax",
    ))
    bug_report = known_bug_scanner.scan_changed_paths(root, paths, baseline_root=baseline_root)
    skipped_paths = bug_report["skipped_paths"]
    checks.append(EvidenceCheck(
        check_id="builtin:known_bug_patterns",
        kind="security",
        status=STATUS_PASSED if bug_report["passed"] else STATUS_FAILED,
        affected_paths=paths,
        summary=json.dumps({
            "errors": bug_report["errors"], "warnings": bug_report["warnings"],
            "findings": bug_report["findings"][:20], "truncated": bug_report["truncated"],
            "skipped_paths": skipped_paths,
            "evidence_summary": bug_report["evidence_summary"],
            "dedupe_summary": bug_report["dedupe_summary"],
            "source_revision_sha256": bug_report["source_revision_sha256"],
            "source_revision_scope": bug_report["source_revision_scope"],
            "pre_existing_count": bug_report["pre_existing_count"],
            "baseline_scope": bug_report["baseline_scope"],
        }, sort_keys=True)[:MAX_SUMMARY_CHARS],
        provenance="builtin:diff_scoped_known_bug_registry.v1",
        error=(
            "" if bug_report["passed"]
            else "high_confidence_known_bug_pattern" if bug_report["errors"]
            else "known_bug_scan_skipped_uninspected_source"
        ),
    ))
    eval_report = eval_artifact_gate.evaluate(root, changed_paths=list(paths))
    if eval_report["configured"]:
        eval_status = (
            STATUS_SKIPPED
            if int(eval_report.get("evaluated_count") or 0) == 0
            else STATUS_PASSED if eval_report["passed"] else STATUS_FAILED
        )
        checks.append(EvidenceCheck(
            check_id="builtin:eval_artifact_truth",
            kind="requirements",
            status=eval_status,
            affected_paths=tuple(
                sorted({
                    str(row.get(key) or "")
                    for row in eval_report.get("artifacts") or []
                    for key in ("summary_path", "rows_path")
                    if row.get(key)
                })
            ),
            summary=(
                "changed_paths_not_applicable"
                if eval_status == STATUS_SKIPPED
                else json.dumps(eval_report, sort_keys=True)[:MAX_SUMMARY_CHARS]
            ),
            provenance="builtin:registry_driven_eval_artifact_gate.v1",
            error="" if eval_status != STATUS_FAILED else "eval_artifact_evidence_diverged",
        ))
    # NF-2026-03110: every changed experiment run JSON must prove that its
    # fitted and held-out touch spans never meet; fit_provenance_gate owns the
    # contract. The FULL changed list is passed, never the capped one, and no
    # row is added when no run JSON changed.
    fit_rows = fit_provenance_gate.evaluate(
        root,
        changed_paths=all_paths,
        run_globs=fit_provenance_gate.load_run_globs(
            Path(policy_root) if policy_root is not None else root
        ) if all_paths else (),
    )
    for fit_row in fit_rows:
        fit_verdict = fit_row["verdict"]
        fit_status, fit_error = (
            (STATUS_PASSED, "") if fit_verdict == fit_provenance_gate.VERDICT_DISJOINT
            else (STATUS_FAILED, "fit_provenance_overlap")
            if fit_verdict == fit_provenance_gate.VERDICT_OVERLAP
            else (STATUS_SKIPPED, "") if fit_row["stated_unproven"]
            else (STATUS_FAILED, "fit_provenance_unproven")
        )
        checks.append(EvidenceCheck(
            check_id=f"builtin:fit_provenance:{fit_row['path']}",
            kind="requirements",
            status=fit_status,
            affected_paths=(str(fit_row["path"]),),
            summary=fit_provenance_gate.summarize(fit_row)[:MAX_SUMMARY_CHARS],
            provenance="builtin:fit_provenance_gate.v1",
            error=fit_error,
        ))
    return checks


def _reachability_record(
    reachability_inputs: Mapping[str, Any] | None,
) -> dict[str, Any]:
    """Report candidate additions no recognised entry point can reach.

    Runs as part of :func:`run_completion_quality_gate` so its findings appear
    in the evidence a manager reads (NF-2026-00304), rather than only when
    someone calls :func:`quality_review.analyze_candidate_reachability` on
    purpose.  Reachability is a non-blocking observation: an unreachable
    addition is NAMED for a manager to dispose of, never a gate failure, and it
    never affects ``passed``.  When no Source Graph reachability inputs are
    available the record says so explicitly (``evaluated`` False) rather than
    silently reading as "all reachable".
    """

    if not reachability_inputs:
        return {
            "schema_id": quality_review.REACHABILITY_SCHEMA_ID,
            "evaluated": False,
            "reason": "reachability_inputs_unavailable",
            "all_reachable": None,
            "blocking": False,
            "gate_action": quality_review.REACHABILITY_GATE_ACTION,
            "entry_point_count": 0,
            "changed_symbol_count": 0,
            "unreachable_additions": [],
            "findings": [],
        }
    record = quality_review.analyze_candidate_reachability(
        changed_symbols=reachability_inputs.get("changed_symbols") or (),
        call_edges=reachability_inputs.get("call_edges") or (),
        reference_edges=reachability_inputs.get("reference_edges") or (),
        entry_points=reachability_inputs.get("entry_points") or (),
    )
    record["evaluated"] = True
    return record


# NF-2026-00598: a failed or not_available check's complete output is written
# to an attempt artifact, and its row carries a short digest of the lines that
# name the violation, so a bounded refusal never has to cut the evidence.
_FAILURE_ARTIFACT_STATUSES = frozenset({STATUS_FAILED, STATUS_NOT_AVAILABLE})
MAX_FAILURE_VIOLATION_LINES = 5
MAX_FAILURE_VIOLATION_LINE_CHARS = 400
_FAILURE_ARTIFACT_NAME_MAX_CHARS = 100
_FAILURE_ARTIFACT_UNSAFE_RE = re.compile(r"[^A-Za-z0-9._-]")


def _failure_artifact_name(check_id: str) -> str:
    """``<safe check_id>-<sha256(check_id)[:12]>.json``; the digest keeps it unique."""

    digest = hashlib.sha256(check_id.encode("utf-8", "surrogatepass")).hexdigest()[:12]
    safe = _FAILURE_ARTIFACT_UNSAFE_RE.sub("_", check_id)[:_FAILURE_ARTIFACT_NAME_MAX_CHARS]
    return f"{safe}-{digest}.json"


def _summary_stdout(summary: str) -> str:
    """Recover a declared check's stdout from its ``stdout:/stderr:`` summary.

    A summary without that shape (a timeout-led one, a builtin check's text) is
    returned whole: it is the only output there is.
    """

    prefix = "stdout:\n"
    if not summary.startswith(prefix):
        return summary
    text = summary[len(prefix):]
    cut = text.find("\nstderr:")
    return text if cut < 0 else text[:cut]


def _failure_violation_lines(summary: str) -> list[str]:
    """At most 5 lines, 400 chars each, naming what the failed check found.

    A JSON report with a ``violations`` list (the declared-invariants shape)
    yields ``<invariant> <path>[:<line>] members=<a,b>: <detail>`` rows; any
    other output yields its failure-marker lines, without context.
    """

    stdout = _summary_stdout(summary)
    try:
        report = json.loads(stdout)
    except (ValueError, RecursionError):
        report = None
    rows = report.get("violations") if isinstance(report, Mapping) else None
    if isinstance(rows, list):
        lines: list[str] = []
        for row in rows:
            if len(lines) >= MAX_FAILURE_VIOLATION_LINES:
                break
            if not isinstance(row, Mapping):
                continue
            where = str(row.get("path") or "")
            line_no = row.get("line")
            if isinstance(line_no, int) and not isinstance(line_no, bool) and line_no > 0:
                where = f"{where}:{line_no}"
            members = row.get("members")
            named = (
                " members=" + ",".join(str(member) for member in members)
                if isinstance(members, list) and members
                else ""
            )
            text = f"{row.get('invariant', '')} {where}{named}: {row.get('detail', '')}"
            lines.append(text[:MAX_FAILURE_VIOLATION_LINE_CHARS])
        return lines
    # Each line is capped first: a marker line longer than the budget would be
    # skipped by the block builder rather than shortened.
    capped = "\n".join(
        line[:MAX_FAILURE_VIOLATION_LINE_CHARS] for line in stdout.splitlines()
    )
    block = _failure_marker_block(
        capped,
        budget=MAX_FAILURE_VIOLATION_LINES * (MAX_FAILURE_VIOLATION_LINE_CHARS + 1),
        context_budget=0,
    )
    return [line for line in block.splitlines() if line != "..."][
        :MAX_FAILURE_VIOLATION_LINES
    ]


def _gate_check_row(check: EvidenceCheck, failure_artifact_dir: Path | None) -> dict[str, Any]:
    """One gate ``checks`` row: ``to_dict()``, plus what a failed check found.

    A failed row always names its violations: ``to_dict()`` cuts the summary, and
    an invariants report lists the passing ones first (NF-2026-03259). With a
    ``failure_artifact_dir`` the complete output is written there too.

    Fail closed: an artifact that cannot be written is recorded as
    ``{'error': 'artifact_write_failed:<Exc>'}`` and never raises, so it can
    never change the check's status or the gate's verdict.
    """

    row = check.to_dict()
    if check.status not in _FAILURE_ARTIFACT_STATUSES:
        return row
    try:
        row["violation_lines"] = _failure_violation_lines(check.summary)
    except Exception:  # noqa: BLE001 - the digest is advisory; the artifact holds the truth
        row["violation_lines"] = []
    if failure_artifact_dir is None:
        return row
    try:
        # Lazy: worker_workspace is a heavy module the gate otherwise never needs.
        from .worker_workspace import write_json_0600

        path = Path(failure_artifact_dir) / _failure_artifact_name(check.check_id)
        write_json_0600(path, {
            "check_id": check.check_id,
            "status": check.status,
            "command": list(check.command),
            "summary": check.summary,
            "error": check.error,
        })
        committed = path.read_bytes()
        row["failure_artifact"] = {
            "path": str(path),
            "sha256": hashlib.sha256(committed).hexdigest(),
            "bytes": len(committed),
        }
    except Exception as exc:  # noqa: BLE001 - a missing artifact never changes the verdict
        row["failure_artifact"] = {"error": f"artifact_write_failed:{type(exc).__name__}"}
    return row


def bounded_failure_refusal(gate: Mapping[str, Any], *, limit: int) -> str:
    """Return ASCII JSON naming a failed gate's blockers, never longer than ``limit``.

    Shape: ``{blockers, failed_checks: [{check_id, status, artifact, sha256,
    violation_lines, violation_lines_omitted[, artifact_error]}],
    failed_checks_omitted, blockers_omitted}``. It shrinks by dropping violation
    lines from the last check backwards, then whole checks from the end, then
    blockers from the end, counting every drop -- it never slices the string, so
    the result always parses. Raises ``ValueError`` when even the empty shape
    cannot fit ``limit``.
    """

    raw_blockers = gate.get("blocking_checks")
    all_blockers = (
        [str(b) for b in raw_blockers] if isinstance(raw_blockers, (list, tuple)) else []
    )
    blockers = all_blockers[:MAX_AFFECTED_PATHS]
    wanted = set(all_blockers)
    failed: list[dict[str, Any]] = []
    failed_omitted = 0
    raw_rows = gate.get("checks")
    for row in raw_rows if isinstance(raw_rows, (list, tuple)) else ():
        if not isinstance(row, Mapping) or str(row.get("check_id")) not in wanted:
            continue
        if len(failed) >= MAX_AFFECTED_PATHS:
            failed_omitted += 1
            continue
        artifact = row.get("failure_artifact")
        artifact = artifact if isinstance(artifact, Mapping) else {}
        raw_lines = row.get("violation_lines")
        lines = (
            [str(line) for line in raw_lines] if isinstance(raw_lines, (list, tuple)) else []
        )
        entry: dict[str, Any] = {
            "check_id": str(row.get("check_id") or ""),
            "status": str(row.get("status") or ""),
            "artifact": str(artifact.get("path") or ""),
            "sha256": str(artifact.get("sha256") or ""),
            "violation_lines": lines[:MAX_FAILURE_VIOLATION_LINES],
            "violation_lines_omitted": max(0, len(lines) - MAX_FAILURE_VIOLATION_LINES),
        }
        if artifact.get("error"):
            entry["artifact_error"] = str(artifact["error"])
        failed.append(entry)
    payload: dict[str, Any] = {
        "blockers": blockers,
        "failed_checks": failed,
        "failed_checks_omitted": failed_omitted,
        "blockers_omitted": len(all_blockers) - len(blockers),
    }
    text = json.dumps(payload, ensure_ascii=True)
    while len(text) > limit:
        with_lines = [entry for entry in failed if entry["violation_lines"]]
        if with_lines:
            with_lines[-1]["violation_lines"].pop()
            with_lines[-1]["violation_lines_omitted"] += 1
        elif failed:
            failed.pop()
            payload["failed_checks_omitted"] += 1
        elif blockers:
            blockers.pop()
            payload["blockers_omitted"] += 1
        else:
            raise ValueError(f"failure_refusal_limit_too_small:{limit}<{len(text)}")
        text = json.dumps(payload, ensure_ascii=True)
    return text


def run_completion_quality_gate(
    repo_root: Path | str,
    *,
    changed_paths: Iterable[str] | None = None,
    requested_risk_tier: str = RISK_LOW,
    risk_signals: Iterable[str] = (),
    reviewer_reports: Iterable[Mapping[str, Any]] = (),
    combined_tree_checks: Iterable[EvidenceCheck | Mapping[str, Any]] = (),
    worker_provider: str = "",
    human_approval: bool = False,
    reachability_inputs: Mapping[str, Any] | None = None,
    combined_tree_scope: bool = False,
    review_meta_gates: bool = True,
    policy_root: Path | str | None = None,
    review_packets: Mapping[str, Mapping[str, Any]] | None = None,
    supplemental_rounds: Mapping[str, int] | None = None,
    replay_binding: Mapping[str, Any] | None = None,
    finding_dispositions: Iterable[Mapping[str, Any]] | None = None,
    corrected_finding_ids: Iterable[str] = (),
    # NF-2026-01189: see :func:`fold_quality_verdict`; default-off.
    corrected_gate_check_ids: Iterable[str] = (),
    overlay_unreachable_reviewers: frozenset[str] = frozenset(),
    baseline_root: Path | str | None = None,
    candidate_changed_path_hashes: Mapping[str, Any] | None = None,
    other_candidate_digests: Mapping[str, Iterable[str]] | None = None,
    failure_artifact_dir: Path | None = None,
    # NF-2026-02834: the CANONICAL repository's policy, read by the caller.
    # ``repo_root`` here is usually the candidate tree, so it is never re-read.
    debt_lifts_low: bool = False,
    # NF-2026-02804: the request's WorkerWorkspace whose validation sandbox
    # runs every declared check; ``None`` marks each executed row host_unsandboxed.
    sandbox_workspace: Any = None,
) -> dict[str, Any]:
    """Execute the mandatory review-quality floor for one task delta.

    Built-in diff syntax checks always run. Every repo-declared check is
    mandatory *when it applies to this delta and tier*: an applicable check
    that runs and reports ``failed`` or ``not_available`` blocks. A check that
    does not apply is skipped with an explicit, recorded reason
    (``risk_below_minimum`` or ``changed_paths_not_applicable``) -- it is never
    silently dropped, and a skipped applicable check is never counted as a
    pass. ``verification_scope`` is ``repository_policy`` only when at least one
    declared check actually EXECUTED; an all-skipped run reports
    ``builtin_and_task_contract_only`` rather than claiming the repository's
    policy governed a verdict none of its checks ran. Optional
    CodeQL/Semgrep/etc. availability is reported truthfully but does not pass
    or fail the task unless the repository declares its exact command in
    ``.aiworkhub/quality.json``.
    """
    root = Path(repo_root)
    affected = tuple(sorted(str(p) for p in (changed_paths or ())))
    try:
        config_status = repo_config_status(policy_root if policy_root is not None else root)
    except MalformedConfigError as exc:
        config_status = {
            "config_present": True,
            "declared_check_count": 0,
            "status": "unverified",
            "reason": str(exc)[:MAX_SUMMARY_CHARS],
        }
    try:
        risk_profile = resolve_risk_profile(requested_risk_tier, signals=risk_signals)
        # ``review_meta_gates`` separates the two halves of a risk profile.
        #
        # The MECHANICAL half (which declared checks apply at this tier) is
        # decidable wherever a candidate's bytes are: it needs only the delta.
        # The REVIEW half -- required reviewer lenses, the combined tree, and
        # explicit human approval -- is decidable only at acceptance, because
        # only then do the reviewer receipts and the verified manager exist.
        #
        # Running the whole profile at ``review_ready`` would therefore refuse
        # every medium-and-higher candidate for evidence that cannot exist yet.
        # Passing ``review_meta_gates=False`` folds the mechanical half at the
        # real effective tier while leaving the review half to ``accept_review``,
        # which still recomputes the FULL profile from scratch. The reported
        # ``risk_profile`` stays the complete one, so the recorded evidence
        # names the true tier and the true required lens set -- the facts a
        # manager needs before deciding -- and ``review_meta_gates_enforced``
        # says, in the record itself, that this fold did not decide them.
        fold_profile = risk_profile
        if combined_tree_scope:
            # The combined-tree validation must carry the parent fold's exact
            # risk tier and signals so a declared check with ``minimum_risk``
            # medium runs here too (otherwise it is skipped as
            # ``risk_below_minimum`` and re-blocks in the parent as a permanent
            # ``combined_tree`` blocker). But the sub-gate must NOT recursively
            # demand its own combined tree, independent reviewers, or human
            # approval: those meta-gates are enforced once, by the parent fold.
            # Stripping them keeps the low-tier behavior the sub-gate always had
            # while adding the correct declared-check applicability tier.
            risk_profile = {
                **risk_profile,
                "combined_tree_required": False,
                "cross_provider_required": False,
                "explicit_human_approval_required": False,
                "required_reviewer_lenses": [],
            }
            fold_profile = risk_profile
        elif not review_meta_gates:
            fold_profile = {
                **risk_profile,
                "combined_tree_required": False,
                "cross_provider_required": False,
                "explicit_human_approval_required": False,
                "required_reviewer_lenses": [],
            }
        checks = run_builtin_static_checks(
            root, changed_paths=affected, baseline_root=baseline_root,
            # NF-2026-03110: run_json_paths is read from the policy authority.
            policy_root=policy_root,
        )
        declared = run_declared_checks(
            root,
            changed_paths=affected,
            effective_risk_tier=str(risk_profile["effective_tier"]),
            policy_root=policy_root,
            # NF-2026-02284: a candidate that changed quality.json supplies the
            # config (policy_root=None) but never the toolchain: imports and
            # repo-wide inputs still resolve from the canonical baseline.
            toolchain_root=policy_root if policy_root is not None else baseline_root,
            sandbox_workspace=sandbox_workspace,
        )
        config_error = ""
    except MalformedConfigError as exc:
        checks = []
        declared = []
        config_error = str(exc)
        risk_profile = {}
        fold_profile = {}
    all_checks = [*checks, *declared]
    try:
        if not risk_profile:
            raise MalformedConfigError(config_error or "risk_profile_unavailable")
        verdict = fold_quality_verdict(
            all_checks,
            risk_profile=fold_profile or risk_profile,
            reviewer_reports=reviewer_reports,
            combined_tree_checks=combined_tree_checks,
            worker_provider=worker_provider,
            human_approval=human_approval,
            config_error=config_error,
            replay_binding=replay_binding,
            review_packets=review_packets,
            supplemental_rounds=supplemental_rounds,
            finding_dispositions=finding_dispositions,
            corrected_finding_ids=corrected_finding_ids,
            corrected_gate_check_ids=corrected_gate_check_ids,
            overlay_unreachable_reviewers=overlay_unreachable_reviewers,
            # NF-2026-01056: the candidate binding and the constant-report
            # digests reach the one blind-lens rule (blind_reviewer_lenses).
            candidate_changed_path_hashes=candidate_changed_path_hashes,
            other_candidate_digests=other_candidate_digests,
            debt_lifts_low=debt_lifts_low,
        )
    except MalformedConfigError as exc:
        risk_profile = {}
        verdict = {
            "schema_id": VERDICT_SCHEMA_ID,
            "status": "unverified",
            "passed": False,
            "risk_profile": {},
            "lenses": [],
            "mechanical_checks": [check.to_dict() for check in all_checks],
            "reviewer_reports": [],
            "combined_tree_checks": [],
            "blocking_evidence": ["quality_verdict_schema_error"],
            "refine_required": False,
            "supplemental_inspection": [],
            "config_error": str(exc)[:MAX_SUMMARY_CHARS],
        }
    blockers = list(verdict["blocking_evidence"])
    optional = [optional_gate_status(root, gate).to_dict() for gate in sorted(OPTIONAL_GATES)]
    return {
        "schema_id": "aiworkhub.completion_quality_gate.v1",
        "passed": bool(verdict["passed"]),
        "changed_paths": list(affected[:MAX_AFFECTED_PATHS]),
        # NF-2026-00598: with an artifact dir, each failed/not_available row
        # also names where its complete output was written; without one the
        # rows are exactly ``to_dict()``.
        "checks": [_gate_check_row(check, failure_artifact_dir) for check in all_checks],
        "blocking_checks": blockers,
        "config_error": config_error,
        "optional_gates": optional,
        "risk_profile": risk_profile,
        # NF-2026-00468: when the recomputed tier exceeds the requested one,
        # name the escalating signals and the paths they were derived from.
        "risk_escalation": risk_escalation_provenance(risk_profile, affected),
        # Surfaced on the gate, not only buried in the verdict, because the
        # accept path acts on it: this is the record that says a blind lens
        # is owed one more read of its own sealed packet.
        "supplemental_inspection": list(verdict.get("supplemental_inspection") or []),
        "review_meta_gates_enforced": bool(review_meta_gates and not combined_tree_scope),
        "quality_verdict": verdict,
        "repository_quality_policy": config_status,
        "reachability": _reachability_record(reachability_inputs),
        # verification_scope is derived from what EXECUTED, not from the mere
        # presence of a declared policy. An all-skipped run (every declared
        # check risk_below_minimum- or changed_paths_not_applicable-skipped) did
        # not let the repository's policy govern anything, so it must not claim
        # repository_policy scope.
        "verification_scope": (
            "repository_policy"
            if config_status["status"] == "configured"
            and any(check.status != STATUS_SKIPPED for check in declared)
            else "builtin_and_task_contract_only"
        ),
    }


def risk_escalation_provenance(
    risk_profile: Mapping[str, Any],
    changed_paths: Iterable[str],
) -> dict[str, Any]:
    """Name WHY a profile's effective tier exceeds its requested tier.

    NF-2026-00468: accept_review re-derives the profile from the promoted
    delta, and a sealed low-tier candidate could come back high with no record
    of which observed signal floored it or which paths it was observed on. The
    record names every signal whose floor lies above the requested tier, with
    that floor, plus the bounded changed-path set the signals were derived from.
    An unknown or missing tier is never reported as an escalation.
    """

    requested = str(risk_profile.get("requested_tier") or "")
    effective = str(risk_profile.get("effective_tier") or "")
    known = requested in _RISK_RANK and effective in _RISK_RANK
    escalated = known and _RISK_RANK[effective] > _RISK_RANK[requested]
    escalating: dict[str, str] = {}
    if escalated:
        for signal in risk_profile.get("signals") or ():
            floor = _RISK_SIGNAL_FLOORS.get(str(signal))
            if floor is not None and _RISK_RANK[floor] > _RISK_RANK[requested]:
                escalating[str(signal)] = floor
    return {
        "escalated": bool(escalated),
        "requested_tier": requested,
        "effective_tier": effective,
        "escalating_signals": dict(sorted(escalating.items())),
        "changed_paths": (
            sorted(dict.fromkeys(str(p) for p in changed_paths))[:MAX_AFFECTED_PATHS]
            if escalated
            else []
        ),
    }


REVIEW_READY_RISK_SCHEMA_ID = "aiworkhub.review_ready_risk_observation.v1"


def declared_risk_tier_floor(card: Any) -> str:
    """The tier the manager DECLARED on ``card``, or "" when there is none.

    The same read-back rule ``core`` applies: origin ``derived`` was never
    declared; otherwise the stored ``risk_tier`` when it is a known tier. An
    unknown stored value is ignored, never raised. A floor only: callers fold
    it upward and it can never lower a requested or derived tier.
    """
    if not isinstance(card, Mapping):
        return ""
    if str(card.get("risk_tier_origin") or "").strip().lower() == "derived":
        return ""
    tier = str(card.get("risk_tier") or "").strip().lower()
    return tier if tier in _RISK_RANK else ""


def review_ready_risk_observation(
    card: Mapping[str, Any] | None,
    changed_paths: Iterable[str],
    *,
    destructive_checks: Iterable[EvidenceCheck | Mapping[str, Any]] = (),
    requested_risk_tier: str = RISK_LOW,
    canonical_repo: Path | str | None = None,
    concurrency_evidence: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Name the risk tier and reviewer lenses this candidate will be held to.

    The same ``derive_risk_signals`` -> ``resolve_risk_profile`` pair the accept
    path runs, moved to where its inputs first exist. Measured before this
    existed: ``terminal_review.quality_gate.risk_profile.effective_tier`` was
    ``low`` in 1,370 of 1,370 ``review_ready`` gates that carried a profile, so
    every manager had to predict the tier -- and therefore the lens set -- by
    hand, and 19 accept attempts failed with ``required_reviewer_missing``
    because the prediction was wrong.

    This is an OBSERVATION, never a verdict. It cannot refuse a candidate and
    it cannot lower a bar: ``accept_review`` re-derives the whole profile from
    the promoted delta, with the destructive checks and manager signals it
    alone can supply, and a tier under-named here simply fails closed there.
    Total by construction -- a malformed card or an unknown signal is reported
    in ``error`` rather than raised, because a finalizer must never fail on the
    act of describing its own candidate.
    """

    paths = [str(value) for value in (changed_paths or ())]
    observation: dict[str, Any] = {
        "schema_id": REVIEW_READY_RISK_SCHEMA_ID,
        "requested_tier": str(requested_risk_tier),
        "effective_tier": "",
        "signals": [],
        "required_reviewer_lenses": [],
        "combined_tree_required": None,
        "cross_provider_required": None,
        "explicit_human_approval_required": None,
        "changed_path_count": len(paths),
        "error": "",
    }
    if isinstance(concurrency_evidence, Mapping):
        # NF-2026-03062: persisted (only when measured) so accept_preview and
        # accept_review reuse it while each bound sha256 equals the decided bytes.
        observation["concurrency_evidence"] = dict(concurrency_evidence)
    try:
        signals = derive_risk_signals(
            card if isinstance(card, Mapping) else {},
            paths,
            destructive_checks=destructive_checks,
            concurrency_evidence=concurrency_evidence,
        )
        if canonical_repo is not None and PROTECTED_PATH_SIGNAL not in signals:
            # NF-2026-03057: fold in the canonical repository's OWN list, as
            # accept's derive_effective_risk_profile does, so the tier and the
            # lenses named here are the ones accept will demand. An unreadable
            # list can only ADD the signal (fail closed), never drop it.
            from . import protected_paths_gate

            try:
                repo_hit = bool(
                    protected_paths_gate.protected_changed_paths(
                        paths, protected_paths_gate.load_protected_patterns(canonical_repo)
                    )
                )
            except Exception as exc:  # noqa: BLE001 -- unreadable list is treated as protected
                observation["protected_paths_error"] = f"{type(exc).__name__}:{exc}"[:300]
                repo_hit = True
            if repo_hit:
                signals = sorted({*signals, PROTECTED_PATH_SIGNAL})
        requested = str(requested_risk_tier)
        floor = declared_risk_tier_floor(card)
        if floor and _RISK_RANK[floor] > _RISK_RANK.get(requested, len(_RISK_RANK)):
            requested = floor
        profile = resolve_risk_profile(requested, signals=signals)
    except Exception as exc:  # noqa: BLE001 -- describing a candidate never fails it
        observation["error"] = f"{type(exc).__name__}:{exc}"[:300]
        return observation
    observation.update({
        "effective_tier": str(profile["effective_tier"]),
        "signals": list(profile["signals"]),
        "required_reviewer_lenses": list(profile["required_reviewer_lenses"]),
        "combined_tree_required": bool(profile["combined_tree_required"]),
        "cross_provider_required": bool(profile["cross_provider_required"]),
        "explicit_human_approval_required": bool(
            profile["explicit_human_approval_required"]
        ),
        "risk_escalation": risk_escalation_provenance(profile, paths),
    })
    return observation


def run_review_ready_quality_gate(
    candidate_root: Path | str,
    *,
    card: Mapping[str, Any] | None = None,
    changed_paths: Iterable[str] | None = None,
    canonical_repo: Path | str | None = None,
    reachability_inputs: Mapping[str, Any] | None = None,
    requested_risk_tier: str = RISK_LOW,
    sandbox_workspace: Any = None,
) -> dict[str, Any]:
    """Run the ``review_ready`` completion gate with the candidate's real tier.

    Three facts the finalizer already had the inputs for, and did not record:

    * the effective risk tier and the reviewer lenses it requires -- so the
      manager stops predicting them and stops launching lenses the tier never
      asked for (measured: 194 of 893 launches on accepted targets, 21.7%);
    * the destructive-diff signal that can floor that tier at ``high``;
    * the reachability observation, which had been evaluated in 0 of 299
      accepts because it was only ever computed from a combined tree that no
      longer had a candidate Source Graph index.

    The blocking half is deliberately unchanged: ``review_meta_gates=False``
    keeps the reviewer/approval/combined-tree requirements with
    ``accept_review``, where the evidence for them exists, so this call refuses
    exactly the candidates the low-tier call refused and no others. What grows
    is the record, not the bar. One addition (NF-2026-02922): a failing
    hidden-Unicode check, which accept refuses unconditionally, is refused here
    first so the worker learns why before the card reaches accept.
    """

    affected = [str(value) for value in (changed_paths or ())]
    destructive_rows: list[dict[str, Any]] = []
    destructive_checks: list[EvidenceCheck] = []
    citation_drift_rows: list[dict[str, Any]] = []
    citation_frozen_docs: list[dict[str, Any]] = []
    hidden_unicode_checks: list[EvidenceCheck] = []
    hidden_unicode_error = ""
    hidden_unicode_refusal = ""
    concurrency_evidence: dict[str, Any] | None = None
    if canonical_repo is not None and affected:
        try:
            destructive_checks = list(
                run_destructive_diff_checks(
                    Path(canonical_repo), Path(candidate_root), changed_paths=affected
                )
            )
        except Exception:  # noqa: BLE001 -- a signal source, never a gate failure
            destructive_checks = []
        destructive_rows = [check.to_dict() for check in destructive_checks]
        # NF-2026-03062: the coordinator-measured diff that may clear the
        # concurrency path marker; any failure leaves no evidence (the marker).
        try:
            concurrency_evidence = measure_concurrency_evidence(
                Path(canonical_repo), Path(candidate_root), changed_paths=affected
            )
        except Exception:  # noqa: BLE001 -- absent evidence keeps the path marker
            concurrency_evidence = None
        try:
            citation_drift_rows = run_citation_drift_checks(
                Path(canonical_repo),
                Path(candidate_root),
                changed_paths=affected,
                frozen_docs=citation_frozen_docs,
            )
        except Exception:  # noqa: BLE001 -- advisory signal, never a gate failure
            citation_drift_rows = []
            citation_frozen_docs = []
        # NF-2026-02473: hidden Unicode on added lines, recorded beside the
        # destructive rows. NF-2026-02922: and blocking (see below), with the
        # same refusal text accept_review raises.
        try:
            from .hidden_unicode_gate import refusal_message, run_hidden_unicode_checks

            hidden_unicode_checks = run_hidden_unicode_checks(
                Path(canonical_repo), Path(candidate_root), changed_paths=affected
            )
            hidden_unicode_refusal = refusal_message(hidden_unicode_checks)
        except Exception as exc:  # noqa: BLE001 -- recorded, then blocks (fail closed)
            hidden_unicode_error = f"{type(exc).__name__}:{exc}"[:300]
    observation = review_ready_risk_observation(
        card,
        affected,
        destructive_checks=destructive_checks,
        requested_risk_tier=requested_risk_tier,
        canonical_repo=canonical_repo,
        concurrency_evidence=concurrency_evidence,
    )
    # NF-2026-02344: a sparse worker tree omits the policy file on disk, so
    # unless the candidate changes it, read the canonical policy -- exactly as
    # accept does -- instead of silently loading no declared checks.
    candidate_changes_policy = any(
        posixpath.normpath(path.strip().replace("\\", "/")) == CONFIG_RELATIVE_PATH
        for path in affected
        if path.strip()
    )
    inherit_policy = canonical_repo is not None and not candidate_changes_policy
    gate = run_completion_quality_gate(
        candidate_root,
        changed_paths=affected,
        requested_risk_tier=requested_risk_tier,
        risk_signals=observation["signals"],
        reachability_inputs=reachability_inputs,
        review_meta_gates=False,
        policy_root=canonical_repo if inherit_policy else None,
        # Only findings the candidate INTRODUCES over the canonical copy block.
        baseline_root=canonical_repo,
        sandbox_workspace=sandbox_workspace,
    )
    gate["review_ready_policy_source"] = (
        "canonical_inherited" if inherit_policy else "candidate"
    )
    gate["review_risk_profile"] = observation
    gate["review_ready_destructive_diff_checks"] = destructive_rows
    gate["review_ready_destructive_diff_blockers"] = [
        check.check_id
        for check in destructive_checks
        if check.status == STATUS_FAILED
    ]
    gate["review_ready_hidden_unicode_checks"] = [
        check.to_dict() for check in hidden_unicode_checks
    ]
    gate["review_ready_hidden_unicode_blockers"] = [
        check.check_id
        for check in hidden_unicode_checks
        if check.status == STATUS_FAILED
    ]
    gate["review_ready_hidden_unicode_error"] = hidden_unicode_error
    # NF-2026-02922: a failing hidden-Unicode check (or a scan that could not
    # run: fail closed) blocks here, so the card returns to the worker with the
    # same per-path explanation accept would give. It leads blocking_checks so
    # the finalizer's bounded quality_gate_failed reason keeps it.
    if hidden_unicode_error and not hidden_unicode_refusal:
        hidden_unicode_refusal = "hidden_unicode_scan_error:" + hidden_unicode_error
    gate["review_ready_hidden_unicode_refusal"] = hidden_unicode_refusal
    if hidden_unicode_refusal:
        gate["passed"] = False
        gate["blocking_checks"] = [
            hidden_unicode_refusal,
            *list(gate.get("blocking_checks") or []),
        ]
    # NF-2026-02370: a citing doc outside the card's allowed_writes is drift the
    # worker cannot fix; it is recorded apart and never counted as actionable.
    in_scope_rows, outside_scope_rows = partition_citation_drift_by_scope(
        citation_drift_rows,
        (card or {}).get("allowed_writes") if isinstance(card, Mapping) else None,
    )
    gate["review_ready_citation_drift"] = in_scope_rows
    gate["review_ready_citation_drift_outside_scope"] = outside_scope_rows
    # NF-2026-01058: docs skipped by ``citations-frozen`` are named, never drift.
    gate["review_ready_citation_drift_frozen"] = citation_frozen_docs
    return gate


def _public_python_symbols(source: str) -> set[str]:
    """Return bounded top-level public API names, or an empty set on parse failure."""
    try:
        tree = ast.parse(source)
    except (SyntaxError, ValueError):
        return set()
    names: set[str] = set()
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            if not node.name.startswith("_"):
                names.add(node.name)
    return names


def run_destructive_diff_checks(
    baseline_root: Path | str,
    candidate_root: Path | str,
    *,
    changed_paths: Iterable[str],
) -> list[EvidenceCheck]:
    """Detect high-confidence module replacement using multiple signals.

    This deliberately does not rely on one brittle line threshold. A source
    path blocks only when it is a substantial existing file, loses both a
    large absolute and relative amount of content, and (for Python modules
    with a measurable API) loses most public top-level symbols. The manager
    can explicitly confirm an intentional destructive refactor at accept
    time; workers cannot self-authorize it through their own tests/config.
    """
    baseline = Path(baseline_root)
    candidate = Path(candidate_root)
    changed = tuple(sorted({str(path).replace("\\", "/") for path in changed_paths}))
    tests_changed = any(
        path.startswith("tests/") or "/test" in path or Path(path).name.startswith("test_")
        for path in changed
    )
    checks: list[EvidenceCheck] = []
    # NF-2026-02602: an EOL-only style flip is flagged for every text path,
    # independent of DESTRUCTIVE_SOURCE_SUFFIXES; kept apart so the
    # destructive rows keep their order.
    eol_checks: list[EvidenceCheck] = []
    for relative in changed[:MAX_AFFECTED_PATHS]:
        eol_check = _eol_style_check(baseline, candidate, relative)
        if eol_check is not None:
            eol_checks.append(eol_check)
        # NF-2026-01125: an extensionless baseline maps through its shebang.
        suffix = Path(relative).suffix.lower() or destructive_shebang_suffix(
            baseline / relative
        )
        if suffix not in DESTRUCTIVE_SOURCE_SUFFIXES:
            continue
        before_path = baseline / relative
        after_path = candidate / relative
        if not before_path.is_file():
            continue
        try:
            before = before_path.read_text(encoding="utf-8")
            after = after_path.read_text(encoding="utf-8") if after_path.is_file() else ""
        except (OSError, UnicodeError):
            continue
        before_lines = before.splitlines()
        after_lines = after.splitlines()
        baseline_lines = len(before_lines)
        candidate_lines = len(after_lines)
        removed_lines = max(0, baseline_lines - candidate_lines)
        retained_ratio = candidate_lines / max(1, baseline_lines)
        signals = {
            "substantial_baseline": baseline_lines >= DESTRUCTIVE_MIN_BASELINE_LINES,
            "large_absolute_loss": removed_lines >= DESTRUCTIVE_MIN_REMOVED_LINES,
            "large_relative_loss": retained_ratio <= DESTRUCTIVE_MAX_RETAINED_RATIO,
        }
        before_symbols: set[str] = set()
        after_symbols: set[str] = set()
        if suffix == ".py":
            before_symbols = _public_python_symbols(before)
            after_symbols = _public_python_symbols(after)
            if len(before_symbols) >= DESTRUCTIVE_MIN_PUBLIC_SYMBOLS:
                signals["public_api_loss"] = (
                    len(after_symbols & before_symbols) / len(before_symbols)
                    <= DESTRUCTIVE_MAX_RETAINED_SYMBOL_RATIO
                )
        blocking = all(
            signals.get(name, False)
            for name in ("substantial_baseline", "large_absolute_loss", "large_relative_loss")
        ) and ("public_api_loss" not in signals or signals["public_api_loss"])
        checks.append(EvidenceCheck(
            check_id=f"builtin:destructive_diff:{relative}",
            kind="static_analysis",
            status=STATUS_FAILED if blocking else STATUS_PASSED,
            affected_paths=(relative,),
            summary=(
                f"baseline_lines={baseline_lines}; candidate_lines={candidate_lines}; "
                f"removed_lines={removed_lines}; retained_ratio={retained_ratio:.3f}; "
                f"public_symbols={len(before_symbols)}->{len(after_symbols)}; "
                f"tests_changed={str(tests_changed).lower()}; signals="
                + ",".join(name for name, active in signals.items() if active)
            ),
            provenance="builtin:manager_accept_destructive_diff",
            error=(
                "high-confidence destructive module replacement requires explicit manager confirmation"
                if blocking else ""
            ),
        ))
    return checks + eol_checks


def _eol_style_check(baseline: Path, candidate: Path, relative: str) -> EvidenceCheck | None:
    """A failed row for an LF<->CRLF style flip of one text path (NF-2026-02602).

    Only a path that is decodable UTF-8 text without NUL bytes on both sides
    is compared; an unchanged style, a missing side or a non-text side emits
    nothing. Counts come from raw bytes because universal-newline text reads
    drop every CR.
    """
    from .promotion_merge import crlf_dominant, line_ending_counts

    before_path = baseline / relative
    after_path = candidate / relative
    if not before_path.is_file() or not after_path.is_file():
        return None
    try:
        before = before_path.read_bytes()
        after = after_path.read_bytes()
    except OSError as exc:
        # Fail closed: a path is_file() just saw but cannot read is not an
        # unchanged style; the manager confirms it like a flip.
        return EvidenceCheck(
            check_id=f"builtin:eol_style:{relative}",
            kind="static_analysis",
            status=STATUS_FAILED,
            affected_paths=(relative,),
            summary=f"unreadable={type(exc).__name__}",
            provenance="builtin:manager_accept_destructive_diff",
            error=(
                "line-ending style check could not read the path; "
                "requires explicit manager confirmation"
            ),
        )
    try:
        before.decode("utf-8")
        after.decode("utf-8")
    except UnicodeError:
        return None
    if b"\0" in before or b"\0" in after:
        return None
    before_crlf, before_lf = line_ending_counts(before)
    after_crlf, after_lf = line_ending_counts(after)
    lf_to_crlf = before_crlf == 0 and before_lf > 0 and crlf_dominant(after)
    crlf_to_lf = crlf_dominant(before) and after_crlf == 0 and after_lf > 0
    if not (lf_to_crlf or crlf_to_lf):
        return None
    return EvidenceCheck(
        check_id=f"builtin:eol_style:{relative}",
        kind="static_analysis",
        status=STATUS_FAILED,
        affected_paths=(relative,),
        summary=(
            f"baseline_crlf_lines={before_crlf}; baseline_lf_lines={before_lf}; "
            f"candidate_crlf_lines={after_crlf}; candidate_lf_lines={after_lf}; "
            f"flip={'lf_to_crlf' if lf_to_crlf else 'crlf_to_lf'}"
        ),
        provenance="builtin:manager_accept_destructive_diff",
        error="line-ending style flipped (eol-only rewrite) requires explicit manager confirmation",
    )


CITATION_DRIFT_MAX_DOCS = 2000
CITATION_DRIFT_MAX_FILE_BYTES = 1024 * 1024
CITATION_DRIFT_MAX_ROWS = 200
CITATION_DRIFT_GIT_TIMEOUT_SECONDS = 15
CITATION_DRIFT_STATUS_MOVED = "moved"
CITATION_DRIFT_STATUS_TARGET_CHANGED = "target_changed"
CITATION_DRIFT_STATUS_SYMBOL_MISSING = "symbol_missing"
# Not a drift status: names a doc skipped by its ``citations-frozen`` marker,
# reported only through ``run_citation_drift_checks(frozen_docs=...)``.
CITATION_DRIFT_STATUS_FROZEN = "frozen"
CITATION_DRIFT_MAX_FROZEN_REASON_CHARS = 200
_CITATION_FROZEN_RE = re.compile(r"<!--\s*citations-frozen:[ \t]*([^\r\n]*?)[ \t]*-->")


def _citation_line_map(before: str, after: str) -> dict[int, int]:
    import difflib

    before_lines = before.replace("\r\n", "\n").split("\n")
    after_lines = after.replace("\r\n", "\n").split("\n")
    mapping: dict[int, int] = {}
    matcher = difflib.SequenceMatcher(None, before_lines, after_lines, autojunk=False)
    for tag, i1, i2, j1, _j2 in matcher.get_opcodes():
        if tag == "equal":
            for offset in range(i2 - i1):
                mapping[i1 + offset + 1] = j1 + offset + 1
    return mapping


# (base lines, candidate text -> its 1-based line numbers, diff-aligned map)
_CitationResolver = tuple[list[str], dict[str, list[int]], dict[int, int]]


def _citation_content_resolver(before: str, after: str) -> _CitationResolver:
    """Index one changed file pair for content-anchored resolution (NF-2026-01058)."""
    index: dict[str, list[int]] = {}
    for number, text in enumerate(after.replace("\r\n", "\n").split("\n"), start=1):
        index.setdefault(text, []).append(number)
    return (
        before.replace("\r\n", "\n").split("\n"),
        index,
        _citation_line_map(before, after),
    )


def _resolve_cited_line(old_line: int, resolver: _CitationResolver) -> int | None:
    """The candidate line holding base line ``old_line``'s TEXT, or None when gone.

    Never a fixed offset. The occurrence the diff aligned with ``old_line`` wins
    -- it is that very line. An occurrence the diff aligned with a different
    base line is that other line, never ours (a deleted duplicate is gone, not
    moved onto its twin); among the rest the one nearest the old position wins
    (the lower line on an exact tie), so the result is deterministic.
    """
    before_lines, index, aligned = resolver
    if old_line < 1 or old_line > len(before_lines):
        return None
    hits = index.get(before_lines[old_line - 1])
    if not hits:
        return None
    paired = aligned.get(old_line)
    if paired is not None:
        return paired
    claimed = set(aligned.values())  # ponytail: O(lines) per citation; precompute in the resolver if docs grow
    hits = [number for number in hits if number not in claimed]
    if not hits:
        return None
    return min(hits, key=lambda number: (abs(number - old_line), number))


def _citations_frozen_reason(text: str) -> str | None:
    """The reason of the first ``<!-- citations-frozen: <reason> -->`` marker.

    A marker with an empty reason does not freeze the doc: an unexplained
    opt-out is not one.
    """
    for match in _CITATION_FROZEN_RE.finditer(text):
        reason = match.group(1).strip()
        if reason:
            return reason[:CITATION_DRIFT_MAX_FROZEN_REASON_CHARS]
    return None


def _unchanged_doc_lines(
    baseline: Path, doc: str, text: str, changed: set[str]
) -> set[int] | None:
    """Candidate line numbers of ``doc`` that are unchanged from base.

    ``None`` means every line is judged: the doc is identical, or its base
    copy is absent while the candidate did not touch it (a sparse or partial
    baseline), or unreadable (fail toward reporting). An empty set means the
    candidate added the doc, so every citation in it is the author's claim.
    """
    base_path = baseline / doc
    base_text = _read_bounded_text(base_path)
    if base_text is None:
        if doc in changed and not os.path.lexists(base_path):
            return set()
        return None
    if base_text == text:
        return None
    return set(_citation_line_map(base_text, text).values())


def _read_bounded_text(path: Path) -> str | None:
    try:
        if path.is_symlink() or not path.is_file():
            return None
        if path.stat().st_size > CITATION_DRIFT_MAX_FILE_BYTES:
            return None
        return path.read_bytes().decode("utf-8")
    except (OSError, UnicodeError):
        return None


def _python_symbol_spans(source: str) -> dict[str, tuple[int, int]] | None:
    """Map dotted ``Class.method`` qualnames to their (first, last) line span."""
    try:
        tree = ast.parse(source)
    except (SyntaxError, ValueError, RecursionError):
        return None
    spans: dict[str, tuple[int, int]] = {}

    def visit(node: ast.AST, prefix: str) -> None:
        for child in ast.iter_child_nodes(node):
            if not isinstance(child, ast.stmt):
                continue
            if isinstance(child, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
                qualname = prefix + child.name
                first = min([child.lineno, *(d.lineno for d in child.decorator_list)])
                spans.setdefault(qualname, (first, child.end_lineno or child.lineno))
                visit(child, qualname + ".")
            else:
                visit(child, prefix)

    try:
        visit(tree, "")
    except RecursionError:
        return None
    return spans


def _enclosing_qualname(spans: dict[str, tuple[int, int]], line: int) -> str | None:
    best: tuple[int, int, str] | None = None
    for qualname, (first, last) in spans.items():
        if first <= line <= last and (
            best is None or (first, -last) > (best[0], -best[1])
        ):
            best = (first, last, qualname)
    return best[2] if best else None


_CITATION_SYMBOL_PATTERN = r"[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*"


def _symbol_citation_row(
    doc: str,
    doc_line: int,
    match: re.Match[str],
    relative: str,
    before_spans: dict[str, tuple[int, int]],
    after_spans: dict[str, tuple[int, int]],
) -> dict[str, Any] | None:
    qualname = match.group(1)
    start = int(match.group(2)) if match.group(2) else None
    end = int(match.group(3)) if match.group(3) else None
    span = after_spans.get(qualname)
    if span is None:
        if qualname not in before_spans:
            return None
        status = CITATION_DRIFT_STATUS_SYMBOL_MISSING
        replacement = None
    else:
        given = [number for number in (start, end) if number is not None]
        if all(span[0] <= number <= span[1] for number in given):
            return None
        status = CITATION_DRIFT_STATUS_MOVED
        replacement = f"{relative}::{qualname}"
    return {
        "doc": doc,
        "doc_line": doc_line,
        "citation": match.group(0),
        "target_path": relative,
        "old_line": start,
        "new_line": None,
        "replacement": replacement,
        "status": status,
    }


def run_citation_drift_checks(
    baseline_root: Path | str,
    candidate_root: Path | str,
    *,
    changed_paths: Iterable[str],
    frozen_docs: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """Report Markdown ``path:line`` and ``path::Qual.name`` citations a candidate edit left stale.

    Advisory only: rows never feed a verdict. A moved line citation carries the
    renumbered ``replacement``; a citation whose target line was rewritten is
    ``target_changed`` and has none. Line-citation rows for ``.py`` targets also
    carry ``suggested_citation`` (the non-rotting ``path::qualname`` form).
    A symbol citation only produces a row when the symbol vanished
    (``symbol_missing``) or a given line left its span (``moved``).

    NF-2026-01058: only doc lines byte-identical between base and candidate
    are judged (a line the candidate added or rewrote is its current claim,
    and a doc the candidate added is skipped whole); a cited line is resolved
    by its base TEXT in the candidate (:func:`_resolve_cited_line`), never by
    an offset; a doc carrying ``<!-- citations-frozen: <reason> -->`` yields
    no rows and, when ``frozen_docs`` is given, is appended there as
    ``{"doc", "reason", "status": "frozen"}`` (bounded by the row cap).
    """
    baseline = Path(baseline_root)
    candidate = Path(candidate_root)
    changed = sorted({str(path).replace("\\", "/") for path in changed_paths})
    resolvers: dict[str, _CitationResolver] = {}
    py_spans: dict[str, tuple[Any, Any]] = {}
    for relative in changed[:MAX_AFFECTED_PATHS]:
        if not relative or relative.lower().endswith(".md"):
            continue
        before = _read_bounded_text(baseline / relative)
        after = _read_bounded_text(candidate / relative)
        if before is None or after is None:
            continue
        resolvers[relative] = _citation_content_resolver(before, after)
        if relative.lower().endswith(".py"):
            py_spans[relative] = (_python_symbol_spans(before), _python_symbol_spans(after))
    if not resolvers:
        return []
    try:
        listing = subprocess.run(
            ["git", "-C", str(candidate), "ls-files", "-z", "--", "*.md"],
            capture_output=True,
            stdin=subprocess.DEVNULL,
            timeout=CITATION_DRIFT_GIT_TIMEOUT_SECONDS,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return []
    if listing.returncode != 0:
        return []
    docs = [
        name
        for name in listing.stdout.decode("utf-8", errors="replace").split("\0")
        if name
    ][:CITATION_DRIFT_MAX_DOCS]
    patterns = {
        relative: re.compile(
            r"(?<![\w./\\-])" + re.escape(relative) + r":(\d+)(?:-(\d+))?(?!\d)"
        )
        for relative in resolvers
    }
    symbol_patterns = {
        relative: re.compile(
            r"(?<![\w./\\-])"
            + re.escape(relative)
            + r"::("
            + _CITATION_SYMBOL_PATTERN
            + r")(?::(\d+)(?:-(\d+))?(?!\d))?"
        )
        for relative, (before_spans, after_spans) in py_spans.items()
        if before_spans is not None and after_spans is not None
    }
    rows: list[dict[str, Any]] = []
    changed_set = set(changed)
    for doc in docs:
        text = _read_bounded_text(candidate / doc)
        if text is None:
            continue
        active = [relative for relative in resolvers if relative in text]
        if not active:
            continue
        frozen_reason = _citations_frozen_reason(text)
        if frozen_reason is not None:
            if frozen_docs is not None and len(frozen_docs) < CITATION_DRIFT_MAX_ROWS:
                frozen_docs.append(
                    {
                        "doc": doc,
                        "reason": frozen_reason,
                        "status": CITATION_DRIFT_STATUS_FROZEN,
                    }
                )
            continue
        unchanged = _unchanged_doc_lines(baseline, doc, text, changed_set)
        if unchanged is not None and not unchanged:
            continue
        for doc_line, line in enumerate(text.split("\n"), start=1):
            if unchanged is not None and doc_line not in unchanged:
                continue
            for relative in active:
                resolver = resolvers[relative]
                is_python = relative in py_spans
                old_spans = py_spans[relative][0] if is_python else None
                for match in patterns[relative].finditer(line):
                    old_start = int(match.group(1))
                    old_end = int(match.group(2)) if match.group(2) else None
                    if old_start < 1:
                        continue
                    new_start = _resolve_cited_line(old_start, resolver)
                    new_end = (
                        _resolve_cited_line(old_end, resolver) if old_end is not None else None
                    )
                    row: dict[str, Any] = {
                        "doc": doc,
                        "doc_line": doc_line,
                        "citation": match.group(0),
                        "target_path": relative,
                        "old_line": old_start,
                        "new_line": new_start,
                        "replacement": None,
                        "status": CITATION_DRIFT_STATUS_TARGET_CHANGED,
                    }
                    if is_python:
                        enclosing = (
                            _enclosing_qualname(old_spans, old_start)
                            if old_spans is not None
                            else None
                        )
                        row["suggested_citation"] = (
                            f"{relative}::{enclosing}" if enclosing else None
                        )
                        # NF-2026-01165: a cited `def` line whose text the
                        # candidate rewrote (signature change) still names the
                        # symbol's start; resolve it through the symbol's new
                        # first line instead of reporting target_changed.
                        # ponytail: spans start at the first decorator, so a
                        # decorated def cited at its `def` line is not covered.
                        after_spans = py_spans[relative][1]
                        if (
                            new_start is None
                            and old_end is None
                            and enclosing
                            and old_spans is not None
                            and old_spans[enclosing][0] == old_start
                            and after_spans is not None
                            and enclosing in after_spans
                        ):
                            new_start = after_spans[enclosing][0]
                            row["new_line"] = new_start
                    # A range whose ends now resolve out of order no longer
                    # names one span: it is target_changed, never "moved".
                    resolved = new_start is not None and (
                        old_end is None or (new_end is not None and new_end >= new_start)
                    )
                    if resolved:
                        if new_start == old_start and (old_end is None or new_end == old_end):
                            continue
                        row["status"] = CITATION_DRIFT_STATUS_MOVED
                        row["replacement"] = (
                            f"{relative}:{new_start}"
                            if old_end is None
                            else f"{relative}:{new_start}-{new_end}"
                        )
                    rows.append(row)
                    if len(rows) >= CITATION_DRIFT_MAX_ROWS:
                        return rows
                if relative not in symbol_patterns:
                    continue
                before_spans, after_spans = py_spans[relative]
                for match in symbol_patterns[relative].finditer(line):
                    symbol_row = _symbol_citation_row(
                        doc, doc_line, match, relative, before_spans, after_spans
                    )
                    if symbol_row is None:
                        continue
                    rows.append(symbol_row)
                    if len(rows) >= CITATION_DRIFT_MAX_ROWS:
                        return rows
    return rows


def partition_citation_drift_by_scope(
    rows: Iterable[Mapping[str, Any]],
    allowed_writes: Iterable[str] | str | None,
) -> tuple[list[Any], list[Any]]:
    """Split citation-drift rows into ``(in_scope, outside_scope)`` (NF-2026-02370).

    A row is outside scope when its citing file (``doc``) does not match the
    card's ``allowed_writes`` under the same anchored matcher the worker write
    gate uses (:func:`worker_workspace._matches`): the worker cannot edit it, so
    it is not actionable drift. Fail closed toward "in scope": no declared scope,
    a row without a ``doc`` path, or a path/pattern the matcher refuses keeps
    the row in scope exactly as before, so nothing is ever hidden by an
    unreadable scope. Row order is preserved within each side.
    """
    if isinstance(allowed_writes, str):
        allowed_writes = [allowed_writes]
    patterns = [
        value for value in (allowed_writes or ()) if isinstance(value, str) and value.strip()
    ]
    if not patterns:
        return list(rows), []
    from . import worker_workspace

    in_scope: list[Any] = []
    outside_scope: list[Any] = []
    for row in rows:
        doc = row.get("doc") if isinstance(row, Mapping) else None
        inside = True
        if isinstance(doc, str) and doc.strip():
            try:
                inside = worker_workspace._matches(doc, patterns)
            except worker_workspace.WorkspaceError:
                inside = True
        (in_scope if inside else outside_scope).append(row)
    return in_scope, outside_scope


# ---------------------------------------------------------------------------
# Adapters: normalize third-party report formats into EvidenceCheck without
# requiring the producing tool to exist. Each adapter is a pure function over
# already-produced report content (never runs anything itself).
# ---------------------------------------------------------------------------


def adapt_sarif(check_id: str, sarif_doc: Mapping[str, Any]) -> EvidenceCheck:
    runs = sarif_doc.get("runs", []) if isinstance(sarif_doc, Mapping) else []
    results: list[Any] = []
    for run in runs if isinstance(runs, list) else []:
        if isinstance(run, Mapping):
            run_results = run.get("results", [])
            if isinstance(run_results, list):
                results.extend(run_results)
    affected: list[str] = []
    for result in results:
        if not isinstance(result, Mapping):
            continue
        for loc in result.get("locations", []) if isinstance(result.get("locations"), list) else []:
            uri = (
                loc.get("physicalLocation", {})
                .get("artifactLocation", {})
                .get("uri")
                if isinstance(loc, Mapping)
                else None
            )
            if isinstance(uri, str):
                affected.append(uri)
    status = STATUS_FAILED if results else STATUS_PASSED
    return EvidenceCheck(
        check_id=check_id,
        kind="static_analysis",
        status=status,
        affected_paths=tuple(dict.fromkeys(affected)),
        summary=f"{len(results)} SARIF result(s)",
        provenance="adapter:sarif",
    )


def adapt_junit_xml(check_id: str, junit_text: str) -> EvidenceCheck:
    import xml.etree.ElementTree as ET

    try:
        root = ET.fromstring(junit_text)
    except ET.ParseError as exc:
        return EvidenceCheck(
            check_id=check_id,
            kind="test",
            status=STATUS_FAILED,
            summary=f"malformed JUnit XML: {exc}",
            provenance="adapter:junit_xml",
            error=str(exc),
        )
    suites = [root] if root.tag == "testsuite" else list(root.findall("testsuite"))
    total_failures = 0
    total_errors = 0
    total_tests = 0
    affected: list[str] = []
    for suite in suites:
        total_failures += int(suite.attrib.get("failures", 0) or 0)
        total_errors += int(suite.attrib.get("errors", 0) or 0)
        total_tests += int(suite.attrib.get("tests", 0) or 0)
        for case in suite.findall("testcase"):
            if case.find("failure") is not None or case.find("error") is not None:
                classname = case.attrib.get("classname", "")
                if classname:
                    affected.append(classname)
    junit_error = ""
    if total_tests == 0:
        # A report that ran but exercised no tests is the absence of evidence,
        # not a pass. STATUS_NOT_AVAILABLE blocks a mandatory test check on both
        # the declared-check and the combined-tree fold paths; STATUS_SKIPPED
        # blocked on only one, so the two paths disagreed.
        status = STATUS_NOT_AVAILABLE
        junit_error = "junit_zero_tests"
    elif total_failures or total_errors:
        status = STATUS_FAILED
    else:
        status = STATUS_PASSED
    return EvidenceCheck(
        check_id=check_id,
        kind="test",
        status=status,
        affected_paths=tuple(dict.fromkeys(affected)),
        summary=f"{total_tests} test(s), {total_failures} failure(s), {total_errors} error(s)",
        provenance="adapter:junit_xml",
        error=junit_error,
    )


def adapt_coverage_summary(
    check_id: str,
    coverage_doc: Mapping[str, Any],
    *,
    min_percent: float = 0.0,
) -> EvidenceCheck:
    total = coverage_doc.get("total") if isinstance(coverage_doc, Mapping) else None
    percent = None
    if isinstance(total, Mapping):
        lines = total.get("lines")
        if isinstance(lines, Mapping):
            percent = lines.get("pct")
    if percent is None:
        return EvidenceCheck(
            check_id=check_id,
            kind="coverage",
            status=STATUS_NOT_AVAILABLE,
            summary="coverage summary missing total.lines.pct",
            provenance="adapter:coverage_summary",
        )
    try:
        percent_value = float(percent)
    except (TypeError, ValueError):
        return EvidenceCheck(
            check_id=check_id,
            kind="coverage",
            status=STATUS_FAILED,
            summary=f"non-numeric coverage percent: {percent!r}",
            provenance="adapter:coverage_summary",
        )
    status = STATUS_PASSED if percent_value >= min_percent else STATUS_FAILED
    return EvidenceCheck(
        check_id=check_id,
        kind="coverage",
        status=status,
        summary=f"line coverage {percent_value}% (threshold {min_percent}%)",
        provenance="adapter:coverage_summary",
    )


def adapt_benchmark_json(
    check_id: str,
    benchmark_doc: Mapping[str, Any],
) -> EvidenceCheck:
    benchmarks = benchmark_doc.get("benchmarks") if isinstance(benchmark_doc, Mapping) else None
    if not isinstance(benchmarks, list):
        return EvidenceCheck(
            check_id=check_id,
            kind="benchmark",
            status=STATUS_NOT_AVAILABLE,
            summary="benchmark JSON missing 'benchmarks' array",
            provenance="adapter:benchmark_json",
        )
    return EvidenceCheck(
        check_id=check_id,
        kind="benchmark",
        status=STATUS_PASSED if benchmarks else STATUS_SKIPPED,
        summary=f"{len(benchmarks)} benchmark(s) recorded",
        provenance="adapter:benchmark_json",
    )


def adapt_ai_reviewer_findings(
    check_id: str,
    findings: Iterable[Mapping[str, Any]],
    *,
    max_findings: int = 50,
) -> EvidenceCheck:
    bounded = list(findings)[:max_findings]
    affected = tuple(
        dict.fromkeys(str(f.get("file")) for f in bounded if isinstance(f, Mapping) and f.get("file"))
    )
    status = STATUS_FAILED if bounded else STATUS_PASSED
    return EvidenceCheck(
        check_id=check_id,
        kind="ai_review",
        status=status,
        affected_paths=affected,
        summary=f"{len(bounded)} bounded AI reviewer finding(s)",
        provenance="adapter:ai_reviewer_findings",
    )


# ---------------------------------------------------------------------------
# Optional-gate policy metadata: risk-based, read-only. Absence of a tool is
# not_available, never a silent pass and never a hard failure by default.
# ---------------------------------------------------------------------------


def optional_gate_status(repo_root: Path | str, gate: str) -> EvidenceCheck:
    if gate not in OPTIONAL_GATES:
        raise MalformedConfigError(f"unknown optional gate: {gate!r}")
    binary_name = "osv-scanner" if gate == "osv" else gate
    available = _which(binary_name) is not None
    meta = OPTIONAL_GATES[gate]
    return EvidenceCheck(
        check_id=f"optional_gate:{gate}",
        kind=str(meta["category"]),
        status=STATUS_NOT_AVAILABLE if not available else STATUS_SKIPPED,
        summary=f"risk_tier={meta['risk_tier']} blocking_by_default={meta['blocking_by_default']}",
        provenance=f"policy:optional_gate:{gate}",
    )


def quality_reviewer_contract() -> dict[str, Any]:
    """Cross-provider read-only quality_reviewer contract descriptor.

    Represented in evidence only -- this contract can never mutate the repo.
    """

    return {
        "schema_id": VERDICT_SCHEMA_ID,
        "role": "quality_reviewer",
        "read_only": True,
        "can_mutate_repo": False,
        "cross_provider": True,
        "judgment_lenses": sorted(JUDGMENT_LENSES),
        "finding_severities": sorted(VALID_SEVERITIES),
        "reviewer_verdict_accepted": False,
        "max_reports": MAX_REVIEW_REPORTS,
        "max_findings_per_report": MAX_REVIEW_FINDINGS,
    }


def quality_verdict_contract() -> dict[str, Any]:
    """Read-only schema/authority description for UI and model consumers."""

    return {
        "schema_id": VERDICT_SCHEMA_ID,
        "verdict_owner": "pure_deterministic_fold",
        "model_verdict_accepted": False,
        "quality_lenses": list(QUALITY_LENSES),
        # The lens status vocabulary a consumer must validate a row against,
        # published straight from VALID_STATUSES -- the same constant the fold
        # writes and validates against -- so a consumer can learn that
        # reviewer_could_not_inspect exists without a second hand-written list.
        "lens_statuses": sorted(VALID_STATUSES),
        "blocking_severities": sorted(BLOCKING_SEVERITIES),
        "risk_tiers": list(RISK_TIERS),
        "risk_signal_floors": dict(sorted(_RISK_SIGNAL_FLOORS.items())),
        "profiles": {
            tier: {
                **dict(_RISK_PROFILES[tier]),
                "required_reviewer_lenses": list(
                    _RISK_PROFILES[tier]["required_reviewer_lenses"]
                ),
            }
            for tier in RISK_TIERS
        },
    }


def build_evidence_packet(
    repo_root: Path | str,
    *,
    changed_paths: Iterable[str] | None = None,
) -> dict[str, Any]:
    """Assemble the full canonical evidence packet: profile + declared checks
    + optional-gate policy metadata + the read-only reviewer contract."""

    root = Path(repo_root)
    try:
        config_status = repo_config_status(root)
        declared_checks = [
            c.to_dict() for c in declared_check_descriptors(root, changed_paths=changed_paths)
        ]
        config_error = ""
    except MalformedConfigError as exc:
        config_status = {
            "config_present": True,
            "declared_check_count": 0,
            "status": "unverified",
            "reason": str(exc)[:MAX_SUMMARY_CHARS],
        }
        declared_checks = []
        config_error = str(exc)
    optional_gates = [
        optional_gate_status(root, gate).to_dict() for gate in sorted(OPTIONAL_GATES.keys())
    ]
    return {
        "schema_id": SCHEMA_ID,
        "repo_root": str(root),
        "profile": build_zero_config_profile(root),
        "declared_checks": declared_checks,
        "repository_quality_policy": config_status,
        "status": config_status["status"],
        "ok": config_status["status"] == "configured",
        "config_error": config_error,
        "optional_gates": optional_gates,
        "quality_reviewer_contract": quality_reviewer_contract(),
        "quality_verdict_contract": quality_verdict_contract(),
        "eval_artifact_contract": {
            "schema_id": eval_artifact_gate.SCHEMA_ID,
            "registry_path": eval_artifact_gate.REGISTRY_RELATIVE_PATH.as_posix(),
            "zero_eligible_rows": "inconclusive_never_pass",
            "summary_authority": "recomputed_from_registered_rows",
        },
    }
