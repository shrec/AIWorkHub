"""Candidate-retention and immutable-input evidence for process launches."""

from __future__ import annotations

import hashlib
import json
import os
import stat
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping

from . import worker_supervisor
from .process_launcher_acceptance import changed_path_hashes
from .tree_baseline_projection import card_workspace_metadata, fold_baseline_map
from .worker_workspace import WorkerWorkspace, WorkspaceError


# NF-2026-01071: ``promotion_conflict`` retains candidate C exactly like a
# validation failure -- its hashes and sealed delta are the rework authority.
DELTA_RETAINING_TERMINAL_STATES = frozenset(
    {"validation_failed", "timed_out", "worker_failed", "promotion_conflict"}
)


def retained_candidate_identity_evidence(
    workspace: WorkerWorkspace,
    metadata: dict[str, Any],
    request_id: str,
    changed: list[str],
    claim_state: str,
    *,
    path_hashes: Mapping[str, str | None] | None = None,
) -> dict[str, Any]:
    if not changed:
        return {}
    # NF-2026-01199: a caller that already captured these bytes passes the
    # hashes it derived from them, so the published identity cannot disagree
    # with the artifact sealed from the same capture.
    if path_hashes is None:
        path_hashes = changed_path_hashes(workspace, changed)
    if not path_hashes or set(path_hashes) != set(changed):
        return {}
    workspace_metadata = card_workspace_metadata(workspace)  # NF-2026-02350
    candidate_authority = {
        "schema_id": "aiworkhub.python_candidate_authority.v1",
        "sources": [
            {
                "path": path,
                "state": (
                    "deleted"
                    if path_hashes[path] is None
                    else "added"
                    if workspace.parent_baseline.get(path) is None
                    else "modified"
                ),
                "bytes_sha256": path_hashes[path],
            }
            for path in sorted(path_hashes)
        ],
    }
    workspace_metadata["python_candidate_authority"] = dict(candidate_authority)
    return {
        "changed_path_hashes": path_hashes,
        "claim_state": claim_state,
        "python_candidate_authority": dict(candidate_authority),
        "workspace": workspace_metadata,
        "request_identity": {
            "request_id": request_id,
            "task_id": str(metadata["task_id"]),
            "runner": str(metadata["runner"]),
            "topic": str(metadata["topic"]),
            "repo": str(workspace.repo),
            "claim_epoch": metadata.get("claim_epoch"),
            "allowed_writes": list(workspace.allowed_writes),
            "base_oid": workspace.base_oid,
            # NF-2026-03151: folded by the same rule as workspace.parent_baseline.
            "parent_baseline": fold_baseline_map(dict(workspace.parent_baseline)),
        },
    }


def retained_candidate_seal_evidence(
    workspace: WorkerWorkspace,
    metadata: dict[str, Any],
    request_id: str,
    changed: list[str],
    claim_state: str,
) -> dict[str, Any]:
    """Publish the retained hashes AND the sealed delta from ONE capture.

    NF-2026-01199: both failure paths used to hash the retained worktree and
    then re-read it to seal, so any writer between the two reads (a still
    running validation child, an editor, a normalizer) published a
    ``changed_path_hashes`` the sealed artifact disagreed with, and the
    successor died in ``worker_workspace.verify_rework_delta_artifact``.  This
    is the success path's invariant (``successful_candidate_evidence``): both
    halves are derived from the same bytes.  When that single capture cannot
    be made, the pair is NOT faked from a second read -- the hashes are
    published alone and the seal is refused by name, which is what a failed
    seal already does for a symlink, an unsafe path or an over-limit
    candidate.
    """
    from . import process_launcher
    from .successful_rework_recovery import (
        capture_candidate_paths,
        captured_path_hashes,
    )

    if not changed:
        return {}
    captured: list[tuple[str, bytes | None]] | None = None
    refused: dict[str, Any] | None = None
    try:
        captured = capture_candidate_paths(workspace.path, changed)
    except (OSError, ValueError, WorkspaceError) as exc:
        refused = {
            "schema_id": "aiworkhub.rework_delta_seal.v1",
            "sealed": False,
            "reason": f"rework_delta_capture_failed:{exc}"[:300],
        }
    evidence = retained_candidate_identity_evidence(
        workspace, metadata, request_id, changed, claim_state,
        path_hashes=None if captured is None else captured_path_hashes(captured),
    )
    if not evidence:
        return {}
    delta = refused or process_launcher._terminal_rework_delta_evidence(
        workspace, metadata, request_id, changed, captured_entries=captured,
    )
    if delta is not None:
        evidence["rework_delta"] = delta
    return evidence


def is_rework_attempt(metadata: Mapping[str, Any]) -> bool:
    predecessor = metadata.get("rework_predecessor")
    return isinstance(predecessor, dict) and bool(predecessor)


# NF-2026-01370 (a). One constant, minted here beside ``is_rework_attempt``
# because this is the module that already owns what "a rework attempt" means.
REWORK_NO_DELTA = "rework_no_delta"

# How much of the refused path list travels with the reason. Bounded: the
# refusal names which paths were reproduced, it is not a place for an
# unbounded manifest.
MAX_REWORK_NO_DELTA_REASON_PATH_CHARS = 400

# NF-2026-01405. The one recorded predecessor terminal for which reproducing
# the predecessor's exact bytes IS the recovery rather than ignored reject
# findings: a predecessor whose terminal was ``validation_failed`` never had a
# passing validation, so re-running those bytes through validation is the only
# thing that can decide them. Every other terminal -- ``review_ready`` (an
# ordinary manager reject), ``worker_failed``, ``finalize_failed``, anything
# else -- keeps the refusal, and so does an absent or non-matching field:
# unknown is never an exemption.
REWORK_NO_DELTA_EXEMPT_PREDECESSOR_TERMINAL = "validation_failed"

# NF-2026-01555. The manager-attributed ``failure_category`` values for which
# the predecessor's bytes were never at fault, so reproducing them is the
# recovery. ``candidate_code`` is deliberately absent, and so is every unknown
# value: unknown is never an exemption.
REWORK_NO_DELTA_EXEMPT_FAILURE_CATEGORIES = frozenset({
    "validation_environment",
    "provider_runtime",
    "dependency_or_route",
    "cancellation_or_timeout",
    "base_drift",
})

REJECTION_DISPOSITION_SCHEMA_ID = "aiworkhub.rejection_disposition.v1"


def _operational_disposition_exempts(
    metadata: Mapping[str, Any], predecessor: Mapping[str, Any]
) -> bool:
    disposition = metadata.get("rejection_disposition")
    if not isinstance(disposition, dict):
        return False
    if disposition.get("schema_id") != REJECTION_DISPOSITION_SCHEMA_ID:
        return False
    request_id = predecessor.get("request_id")
    if not isinstance(request_id, str) or not request_id.strip():
        return False
    disposition_request_id = disposition.get("request_id")
    same_request = (
        isinstance(disposition_request_id, str)
        and disposition_request_id == request_id.strip()
    )
    # NF-2026-01797: a retry that carries the rejected delta into a new
    # predecessor request keeps the disposition only for those exact bytes.
    hashes = disposition.get("changed_path_hashes")
    same_content = (
        _digest_map(hashes) is not None
        and hashes == predecessor.get("changed_path_hashes")
    )
    if not (same_request or same_content):
        return False
    category = disposition.get("failure_category")
    return (
        isinstance(category, str)
        and category in REWORK_NO_DELTA_EXEMPT_FAILURE_CATEGORIES
    )


TERMINAL_RETRY_SCHEMA_ID = "aiworkhub.terminal_retry.v1"


def _digest_map(value: Any) -> dict[str, str | None] | None:
    # A None digest is a sealed deletion, not an unknown.
    if not isinstance(value, dict) or not value or not all(
        isinstance(path, str) and (digest is None or isinstance(digest, str) and digest)
        for path, digest in value.items()
    ):
        return None
    return dict(value)


def _rejected_bytes(
    workspace: WorkerWorkspace,
    metadata: Mapping[str, Any],
    disposition: Mapping[str, Any],
) -> dict[str, str | None] | None:
    """The bytes the card's last reject adjudicated, or ``None`` when unknown."""
    pinned = _digest_map(disposition.get("changed_path_hashes"))
    if pinned is not None:
        return pinned
    # Legacy disposition: read the bytes back from the review_ready ledger row
    # of the request it rejected.
    from . import task_store

    request_id = disposition.get("request_id")
    task_id = metadata.get("task_id")
    if not isinstance(request_id, str) or not isinstance(task_id, str):
        return None
    return task_store.review_ready_changed_path_hashes(
        workspace.repo, task_id, request_id.strip()
    )


def _terminal_retry_bytes_never_rejected(
    workspace: WorkerWorkspace,
    metadata: Mapping[str, Any],
    predecessor: Mapping[str, Any],
) -> bool:
    from .core import _RETRYABLE_OPERATIONAL_TERMINAL_SUBSTATUSES

    retry = metadata.get("terminal_retry")
    if not isinstance(retry, dict) or retry.get("schema_id") != TERMINAL_RETRY_SCHEMA_ID:
        return False
    substatus = retry.get("terminal_substatus")
    if (
        not isinstance(substatus, str)
        or substatus not in _RETRYABLE_OPERATIONAL_TERMINAL_SUBSTATUSES
    ):
        return False
    # The retry must have carried THIS predecessor, so the exemption and the
    # bytes it exempts can never describe two different requests.
    request_id = predecessor.get("request_id")
    if (
        retry.get("predecessor_carry") != "carried"
        or not isinstance(request_id, str)
        or not request_id.strip()
        or retry.get("request_id") != request_id.strip()
    ):
        return False
    carried = _digest_map(predecessor.get("changed_path_hashes"))
    if carried is None:
        return False
    disposition = metadata.get("rejection_disposition")
    if disposition is None:
        # Never rejected: no disposition AND a projected, false feedback flag.
        return metadata.get("review_feedback_present") is False
    if (
        not isinstance(disposition, dict)
        or disposition.get("schema_id") != REJECTION_DISPOSITION_SCHEMA_ID
    ):
        return False
    rejected = _rejected_bytes(workspace, metadata, disposition)
    return rejected is not None and rejected != carried


def _validation_amended_since_predecessor(
    workspace: WorkerWorkspace, metadata: Mapping[str, Any]
) -> bool:
    from . import process_launcher_ext7

    return process_launcher_ext7.validation_amended_since_predecessor(
        metadata,
        task_id=metadata.get("task_id"),
        process_dir=process_launcher_ext7.launch_process_dir(metadata, workspace.repo),
    )


def rework_no_delta_refusal(
    workspace: WorkerWorkspace,
    metadata: Mapping[str, Any],
    changed: list[str],
    *,
    validation_only_replay: bool,
) -> str:
    """Name a rework attempt that reproduced its predecessor byte for byte.

    NF-2026-01370 (a). ``worker_workspace.validate_required_outputs`` counts
    the SEALED inherited predecessor delta as a change. That is correct for a
    ``validation_only_replay`` -- no provider ran, so there is nothing new to
    require -- and a false green for a provider-relaunched rework: an attempt
    that edited nothing still arrives at the finalizer with the predecessor's
    paths in ``changed`` and reaches ``review_ready``.

    The refusal is minted only when the attempt's changed path SET and every
    per-path SHA-256 equal the rejected predecessor's ``changed_path_hashes``
    -- the sealed inherited delta, re-measured through the same
    ``changed_path_hashes`` owner the retention path seals with, so the two
    sides can never be two different measurements. One
    changed byte, one added path or one removed path is a real delta and is
    never refused. An empty, absent or non-string-digest predecessor record
    proves no identity to compare against, so it mints nothing and leaves the
    ordinary mandatory-output and quality gates to decide.

    NF-2026-01405. The refusal stops a rework that ignored the reject findings
    from reaching review on the predecessor's bytes -- which presumes those
    bytes already passed validation once. When the predecessor's recorded
    terminal substatus was ``validation_failed`` they never did, so re-running
    them IS the recovery and nothing is minted: the ordinary validation,
    quality and required-output gates then decide, a pass reaching
    ``review_ready`` and a failure ending ``validation_failed`` exactly as
    today. The substatus is read from the same ``rework_predecessor`` record
    that publishes the sealed identity, so the exemption and the bytes it
    exempts can never describe two different predecessors.

    NF-2026-01555. A predecessor can also fail for an operational reason with
    correct bytes (a broken validation environment, a provider runtime fault,
    a dependency or route outage, a cancellation or timeout); the manager's
    reject then records ``rejection_disposition`` on the card, and the launch
    packet projects it as ``metadata["rejection_disposition"]``. When that
    disposition carries the ``aiworkhub.rejection_disposition.v1`` schema, its
    ``request_id`` is the very predecessor request the sealed identity pins and
    its ``failure_category`` is a ``str`` in
    ``REWORK_NO_DELTA_EXEMPT_FAILURE_CATEGORIES``, reproducing the bytes IS the
    recovery and nothing is minted. ``candidate_code``, a mismatched or empty
    request_id, a missing, non-dict or wrong-schema disposition and an unknown
    or non-str category keep the refusal: unknown is never an exemption.
    NF-2026-01797: a delta carried into a new predecessor request is matched by
    content instead -- the disposition's non-empty ``changed_path_hashes`` equal
    the predecessor's exactly; absent, empty or differing hashes keep the refusal.

    NF-2026-01952. ``task_retry_terminal`` carries an operationally killed
    attempt's delta into a new predecessor; reproducing bytes no manager ever
    rejected as code is not ignored feedback. Nothing is minted when the
    packet's ``aiworkhub.terminal_retry.v1`` names a substatus in
    ``core._RETRYABLE_OPERATIONAL_TERMINAL_SUBSTATUSES``, carried exactly this
    predecessor request, and the carried bytes differ from the card's last
    rejected bytes -- the disposition's ``changed_path_hashes``, else the
    ``review_ready`` ledger row of its ``request_id`` -- or the card was never
    rejected at all (no disposition and ``review_feedback_present`` is False).
    Unresolvable rejected bytes and bytes identical to them keep the refusal,
    so reject -> no-delta worker_failed -> retry -> carry launders nothing.

    NF-2026-02812. A correct delta can fail only because the manager-authored
    declared validation was incomplete; after the manager amends it, re-running
    the same sealed bytes under the amended validation IS the recovery, not
    ignored feedback. Nothing is minted when the launch metadata's declared
    ``validation`` differs from the ``validation`` recorded in the predecessor's
    own request packet -- the packet of ``rework_predecessor.request_id``, the
    record that pins the sealed bytes, whose ``request_id`` and ``task_id`` must
    match -- read through ``process_launcher_ext7`` (the single owner). An
    absent, unreadable, oversized or malformed predecessor validation is no
    amendment and keeps the refusal; UNCHANGED validation keeps it too. The
    ordinary validation, quality and reviewer gates still decide the attempt.
    """
    if validation_only_replay or not is_rework_attempt(metadata):
        return ""
    predecessor = metadata.get("rework_predecessor") or {}
    if (
        predecessor.get("terminal_substatus")
        == REWORK_NO_DELTA_EXEMPT_PREDECESSOR_TERMINAL
    ):
        return ""
    if _operational_disposition_exempts(metadata, predecessor):
        return ""
    sealed = predecessor.get("changed_path_hashes")
    if not isinstance(sealed, dict) or not sealed:
        return ""
    inherited = {str(path): digest for path, digest in sealed.items()}
    if any(not isinstance(digest, str) or not digest for digest in inherited.values()):
        return ""
    if set(inherited) != set(changed):
        return ""
    current = changed_path_hashes(workspace, list(changed))
    if any(current.get(path) != digest for path, digest in inherited.items()):
        return ""
    # Last, so the ledger is read only for an attempt that really reproduced.
    if _terminal_retry_bytes_never_rejected(workspace, metadata, predecessor):
        return ""
    # NF-2026-02812: the predecessor packet is read only for a reproduction.
    if _validation_amended_since_predecessor(workspace, metadata):
        return ""
    reproduced = ",".join(sorted(inherited))
    return (
        f"{REWORK_NO_DELTA}:"
        + reproduced[:MAX_REWORK_NO_DELTA_REASON_PATH_CHARS]
    )


# NF-2026-01060. A rework worker that concludes the reject reason needs no code
# change declares it on one line of its completion report. The declaration is
# never a pass: it only turns the ``rework_no_delta`` refusal into a reviewable
# ``review_ready`` outcome, and every gate and reviewer still runs.
NO_CHANGE_NEEDED_MARKER = "AIWORKHUB_NO_CHANGE_NEEDED:"
MAX_NO_CHANGE_NEEDED_JUSTIFICATION_CHARS = 2000
# The completion report is worker-controlled: its read is bounded.
MAX_COMPLETION_REPORT_BYTES = 16 * 1024 * 1024
_COMPLETION_REPORT_READ_CHUNK = 1024 * 1024
REWORK_OUTCOME_SCHEMA_ID = "aiworkhub.rework_outcome.v1"
REWORK_OUTCOME_NO_CHANGE_NEEDED = "no_change_needed"
# Launch-metadata keys that name a worker completion report file.
COMPLETION_REPORT_METADATA_KEYS = ("stdout_path", "result_path")
# C0, DEL, C1, and the bidi / zero-width format characters that can make a
# persisted justification render differently from the bytes a reviewer reads.
_UNSAFE_JUSTIFICATION_CHARS: dict[int, None] = dict.fromkeys([
    *range(0x00, 0x20),
    *range(0x7F, 0xA0),
    0x061C,
    *range(0x200B, 0x2010),
    *range(0x202A, 0x202F),
    *range(0x2060, 0x2065),
    *range(0x2066, 0x206A),
    0xFEFF,
])


def sanitise_justification(text: str) -> str:
    """Delete control and bidi/zero-width format characters, then strip."""
    return text.translate(_UNSAFE_JUSTIFICATION_CHARS).strip()


def no_change_needed_justification(texts: Iterable[str]) -> str | None:
    """The sanitised justification of the LAST declaration, or ``None``.

    Only the last ``AIWORKHUB_NO_CHANGE_NEEDED:`` line counts, so a later
    empty or oversized declaration refuses an earlier valid one. Oversized is
    measured on the declared text before sanitising and is refused, never
    truncated; a declaration that sanitises to nothing is refused as empty.
    """
    declared: str | None = None
    for text in texts:
        for line in text.split("\n"):
            stripped = line.strip()
            if stripped.startswith(NO_CHANGE_NEEDED_MARKER):
                declared = stripped[len(NO_CHANGE_NEEDED_MARKER):].strip()
    if declared is None or len(declared) > MAX_NO_CHANGE_NEEDED_JUSTIFICATION_CHARS:
        return None
    return sanitise_justification(declared) or None


def _read_completion_report(path: str | os.PathLike[str]) -> bytes | None:
    """At most the last 16 MiB of one regular report file, else ``None``."""
    try:
        before = os.lstat(path)
    except (OSError, ValueError):
        return None
    # lstat is only a pre-filter: a FIFO, device or symlink is skipped before
    # open, but the path can be swapped between this lstat and the open below.
    if not stat.S_ISREG(before.st_mode):
        return None
    flags = (
        os.O_RDONLY
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_NONBLOCK", 0)
        | getattr(os, "O_BINARY", 0)
    )
    try:
        fd = os.open(path, flags)
    except (OSError, ValueError):
        return None
    try:
        # The post-open fstat is the guard: it describes the object this fd
        # actually opened, so a swapped-in FIFO, device or other file (never
        # blocked on thanks to O_NONBLOCK) is ignored, never read.
        opened = os.fstat(fd)
        if (
            not stat.S_ISREG(opened.st_mode)
            or opened.st_ino != before.st_ino
            or opened.st_dev != before.st_dev
        ):
            return None
        if opened.st_size > MAX_COMPLETION_REPORT_BYTES:
            # The final result is at the end of the stream; keep the tail.
            os.lseek(fd, opened.st_size - MAX_COMPLETION_REPORT_BYTES, os.SEEK_SET)
        chunks: list[bytes] = []
        remaining = MAX_COMPLETION_REPORT_BYTES
        while remaining > 0:
            chunk = os.read(fd, min(remaining, _COMPLETION_REPORT_READ_CHUNK))
            if not chunk:
                break
            chunks.append(chunk)
            remaining -= len(chunk)
        return b"".join(chunks)
    except OSError:
        return None
    finally:
        os.close(fd)


def completion_report_texts(paths: Iterable[str | os.PathLike[str]]) -> list[str]:
    """The worker's final result texts from its stdout/result report files.

    A JSON-lines provider stream contributes only its final/assistant result
    events, read through ``process_launcher._research_result_text`` (the one
    owner of those shapes), so a marker echoed in tool output never counts. A
    file with no JSON event at all is a plain-text report and counts whole.
    Unreadable, non-regular, symlinked or swapped files are ignored.
    """
    from .process_launcher import _research_result_text

    texts: list[str] = []
    for path in paths:
        payload = _read_completion_report(path)
        if not payload:
            continue
        decoded = payload.decode("utf-8", errors="replace")
        saw_event = False
        for raw_line in decoded.splitlines():
            try:
                event = json.loads(raw_line)
            except ValueError:
                continue
            if not isinstance(event, dict):
                continue
            saw_event = True
            text = _research_result_text(event)
            if text:
                texts.append(text)
        if not saw_event:
            texts.append(decoded)
    return texts


def rework_no_change_needed_outcome(
    metadata: Mapping[str, Any], refusal: str
) -> dict[str, Any]:
    """The ``rework_outcome`` evidence that answers a ``rework_no_delta`` refusal.

    Empty -- so the refusal stands -- unless ``refusal`` is exactly a
    ``rework_no_delta`` refusal, the predecessor request is named, and the
    worker's completion report carries a valid last declaration. Any other
    refusal is never converted.
    """
    if not isinstance(refusal, str) or not refusal.startswith(REWORK_NO_DELTA + ":"):
        return {}
    predecessor = metadata.get("rework_predecessor")
    request_id = predecessor.get("request_id") if isinstance(predecessor, dict) else None
    if not isinstance(request_id, str) or not request_id.strip():
        return {}
    paths = [
        value
        for key in COMPLETION_REPORT_METADATA_KEYS
        if isinstance(value := metadata.get(key), str) and value
    ]
    justification = no_change_needed_justification(completion_report_texts(paths))
    if justification is None:
        return {}
    return {
        "schema_id": REWORK_OUTCOME_SCHEMA_ID,
        "outcome": REWORK_OUTCOME_NO_CHANGE_NEEDED,
        "justification": justification,
        "predecessor_request_id": request_id.strip(),
    }


# NF-2026-01370 (b). The typed marker that says WHY source_graph is reported
# missing, so the gate evidence explains itself instead of only naming the
# tool.
SOURCE_GRAPH_LIVE_CALLS_ALL_FAILED = "source_graph_live_calls_all_failed"


def source_graph_orientation_voided(
    failed_source_graph_calls: int | None,
    *,
    live_calls: int,
    successful_calls: int,
) -> bool:
    """Say whether injected orientation may no longer satisfy ``source_graph``.

    NF-2026-01370 (b). Supervisor-injected orientation records the
    COORDINATOR's own pre-launch query. It is evidence that the initial call
    was already executed, and it says nothing at all about a worker that
    issued live Source Graph calls and had EVERY one of them fail: crediting
    it there turns a worker that discovered nothing into a satisfied gate.

    ``failed_source_graph_calls`` is the already-decoded authenticated count.
    ``None`` is a malformed count from the authenticated ledger and voids
    orientation (an unreadable failure record is never a zero); an ABSENT
    count decodes to ``0`` and voids nothing, so a verifier that never
    reported the field behaves exactly as before.
    """
    if live_calls > 0 or successful_calls > 0:
        return False
    if failed_source_graph_calls is None:
        return True
    return failed_source_graph_calls >= 1


def retained_rework_candidate_evidence(
    terminal_state: str,
    workspace: WorkerWorkspace,
    metadata: dict[str, Any],
    request_id: str,
    changed: list[str],
    claim_state: str,
) -> dict[str, Any]:
    if terminal_state not in DELTA_RETAINING_TERMINAL_STATES or not changed:
        return {}
    try:
        return retained_candidate_seal_evidence(
            workspace, metadata, request_id, changed, claim_state
        )
    except WorkspaceError:
        return {}


def path_manifest(base: Path, declared: list[str]) -> dict[str, dict[str, Any]]:
    """Return a bounded deterministic manifest for declared relative paths."""

    try:
        base_resolved = base.resolve()
    except OSError:
        base_resolved = base
    manifest: dict[str, dict[str, Any]] = {}
    for relative in declared:
        relative = str(relative)
        target = base / relative
        if target.is_symlink():
            manifest[relative] = {"kind": "missing"}
            continue
        try:
            resolved = target.resolve()
        except OSError:
            manifest[relative] = {"kind": "missing"}
            continue
        if resolved != base_resolved and base_resolved not in resolved.parents:
            manifest[relative] = {"kind": "missing"}
            continue
        if resolved.is_dir():
            try:
                names = sorted(path.name for path in resolved.iterdir())
            except OSError:
                manifest[relative] = {"kind": "missing"}
                continue
            digest = hashlib.sha256()
            for name in names:
                child = resolved / name
                try:
                    size = child.stat().st_size if child.is_file() else -1
                except OSError:
                    size = -1
                digest.update(f"{name}:{size}\n".encode())
            manifest[relative] = {
                "kind": "dir",
                "entry_count": len(names),
                "listing_sha256": digest.hexdigest(),
            }
        elif resolved.is_file():
            try:
                data = resolved.read_bytes()
            except OSError:
                manifest[relative] = {"kind": "missing"}
                continue
            manifest[relative] = {
                "kind": "file",
                "sha256": hashlib.sha256(data).hexdigest(),
                "size": len(data),
                "line_count": data.count(b"\n"),
            }
        else:
            manifest[relative] = {"kind": "missing"}
    return manifest


# NF-2026-02373: the launch reply names the deadline worker_supervisor applies.
TIMEOUT_POLICY_STALL_GATED = "stall_gated"
MEASURED_AT_TERMINAL_REASON = "measured_at_terminal"
_MEASURE_ERROR_CHARS = 200
_REQUIRED_OUTPUT_MISMATCH_PREFIX = "required_output_mismatch:"


def stall_policy_fields() -> dict[str, Any]:
    """Launch-reply keys for the stall-gated deadline (no wall-clock kill)."""

    return {
        "timeout_policy": TIMEOUT_POLICY_STALL_GATED,
        "stall_window_seconds": worker_supervisor.DEFAULT_STALL_WINDOW_SECONDS,
    }


def _bounded_exc(exc: BaseException) -> str:
    return f"{type(exc).__name__}:{str(exc)[:_MEASURE_ERROR_CHARS]}"


def _hash_present_path(root: Path, relative: str) -> dict[str, Any] | None:
    # A violation path comes from validator diagnostics a worker can steer:
    # hash only a plain relative path that resolves inside ``root``.
    candidate = Path(relative)
    if not relative or candidate.anchor or ".." in candidate.parts:
        return None
    target = root / candidate
    try:
        target.resolve().relative_to(Path(root).resolve())
    except (OSError, ValueError):
        return None
    if target.is_symlink() or not target.is_file():
        return None
    data = target.read_bytes()
    mode = stat.S_IMODE(target.stat().st_mode)
    return {
        "path": relative,
        "bytes": len(data),
        # Same ``file:<mode>:<hex>`` form validate_required_outputs records.
        "sha256": f"file:{mode:o}:{hashlib.sha256(data).hexdigest()}",
    }


def _measured_row(
    workspace: WorkerWorkspace,
    pattern: str,
    metadata: Mapping[str, Any],
    validate: Callable[..., list[dict[str, Any]]],
) -> dict[str, Any]:
    row: dict[str, Any] = {
        "pattern": pattern,
        "path": pattern,
        "bytes": None,
        "sha256": "",
        "missing": True,
        "reason": MEASURED_AT_TERMINAL_REASON,
    }
    violations: list[str] = []
    try:
        records = validate(
            workspace,
            [pattern],
            allow_empty=tuple(metadata.get("allow_empty_required_outputs") or []),
            allow_unchanged=tuple(
                metadata.get("allow_unchanged_required_outputs") or []
            ),
        )
        missing = False
    except WorkspaceError as exc:
        text = str(exc)
        if not text.startswith(_REQUIRED_OUTPUT_MISMATCH_PREFIX):
            row["measure_error"] = _bounded_exc(exc)
            return row
        try:
            diagnostics = json.loads(text[len(_REQUIRED_OUTPUT_MISMATCH_PREFIX):])
        except ValueError as parse_exc:
            row["measure_error"] = _bounded_exc(parse_exc)
            return row
        records = list(diagnostics.get("primary_validation_result") or [])
        missing = bool(diagnostics.get("missing_required_artifacts"))
        violations = [
            str(p) for p in diagnostics.get("unchanged_mandatory_outputs") or []
        ] + [
            str(v.get("path") if isinstance(v, dict) else v)
            for v in diagnostics.get("scope_violations") or []
        ]
    matches: dict[str, dict[str, Any]] = {}
    for record in records:
        if isinstance(record, dict) and record.get("path"):
            relative = str(record["path"])
            matches[relative] = {
                "path": relative,
                "bytes": record.get("bytes"),
                "sha256": str(record.get("sha256") or ""),
            }
    for relative in violations:
        if relative not in matches:
            measured = _hash_present_path(workspace.path, relative)
            if measured is not None:
                matches[relative] = measured
    ordered = [matches[key] for key in sorted(matches)]
    row["missing"] = missing or not ordered
    if violations:
        row["violations"] = sorted(set(violations))
    if len(ordered) == 1:
        row.update(ordered[0])
    elif ordered:
        row["bytes"] = sum(int(m.get("bytes") or 0) for m in ordered)
        row["sha256"] = hashlib.sha256(
            "".join(f"{m['path']}\0{m['sha256']}\n" for m in ordered).encode()
        ).hexdigest()
        row["matches"] = ordered
    return row


def measured_required_output_rows(
    workspace: WorkerWorkspace | None,
    metadata: Mapping[str, Any],
    validate: Callable[..., list[dict[str, Any]]],
    declared_rows: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Measure each declared required output in a live terminal workspace.

    A workspace that is gone (or unreadable) returns ``declared_rows``
    unchanged: absent evidence is never upgraded to a measurement.
    """

    try:
        if workspace is None or not Path(workspace.path).is_dir():
            return declared_rows
    except OSError:
        return declared_rows
    rows: list[dict[str, Any]] = []
    for raw in list(metadata.get("required_outputs") or []):
        pattern = str(raw or "").strip().replace("\\", "/")
        try:
            rows.append(_measured_row(workspace, pattern, metadata, validate))
        except (OSError, WorkspaceError, ValueError) as exc:
            rows.append(
                {
                    "pattern": pattern,
                    "path": pattern,
                    "bytes": None,
                    "sha256": "",
                    "missing": True,
                    "reason": MEASURED_AT_TERMINAL_REASON,
                    "measure_error": _bounded_exc(exc),
                }
            )
    return rows


def harvest_delta_terminal_evidence(
    failure_evidence: dict[str, Any],
    terminal_state: str,
    workspace: WorkerWorkspace | None,
    metadata: dict[str, Any],
    request_id: str,
    *,
    enforce_scope: Callable[[], list[str]],
    claim_state: Callable[[], str],
    retain: Callable[..., dict[str, Any]],
    validate: Callable[..., list[dict[str, Any]]],
) -> None:
    """NF-2026-02373: record the measured delta of a delta-retaining terminal.

    ``changed_paths`` is the measured scope whenever ``enforce_scope``
    returned; retention only ADDS seal evidence.  A scope failure is named in
    ``changed_paths_error``, never flattened into ``[]``.  Nothing here can
    change the terminal state.
    """

    if terminal_state not in DELTA_RETAINING_TERMINAL_STATES:
        return
    changed: list[str] | None = None
    try:
        changed = list(enforce_scope())
    except Exception as exc:  # noqa: BLE001 - evidence only, named below
        failure_evidence["changed_paths_error"] = _bounded_exc(exc)
    if changed is not None:
        retained: dict[str, Any] = {}
        try:
            retained = retain(
                terminal_state, workspace, metadata, request_id, changed, claim_state()
            )
        except Exception as exc:  # noqa: BLE001 - seal is best-effort enrichment
            failure_evidence["retention_error"] = _bounded_exc(exc)
        if retained:
            # NF-2026-01199: hashes and sealed delta come from one capture.
            failure_evidence.update(retained)
        failure_evidence["changed_paths"] = changed
    declared_rows = list(failure_evidence.get("required_outputs") or [])
    try:
        failure_evidence["required_outputs"] = measured_required_output_rows(
            workspace, metadata, validate, declared_rows
        )
    except Exception as exc:  # noqa: BLE001 - keep the declared denominators
        failure_evidence["required_outputs_measure_error"] = _bounded_exc(exc)
