"""Hub-measured proof that a reviewer could not read the candidate (NF-2026-02308).

``quality_evidence.reviewer_report_could_not_inspect`` decides blindness only
from what the reviewer's own report says.  A reviewer whose candidate-overlay
reads all failed, but which still filed ordinary findings from the docs, was
therefore classed sighted.  This module measures the one fact the hub can prove
for itself: the reviewer request's own HMAC-authenticated worker MCP audit
ledger, read through :func:`worker_ai_tools_mcp.verify_audit_ledger` (the ledger
reader the completion gate already uses; there is no second parser).

``overlay_unreachable`` holds when at least one ``source_graph`` call was refused
with a candidate-overlay-unavailable error AND no ``body``/``file``/``diff``/
``bodygrep`` call on the candidate succeeded.  A missing, unreadable or
unverifiable ledger is UNKNOWN, never blind -- the same rule a missing
``usage`` field gets.  The fact is derived only from the ledger: nothing a
model writes in a report can set or clear it, and :func:`stamp_report` strips
any model-supplied ``reviewer_request_id`` before the hub writes its own.

NF-2026-01039: a sealed report with an EMPTY findings list is the exception to
"unknown is never blind": it proves nothing was read, so it is blind unless the
ledger measured a successful candidate-overlay read whose TARGET was one of the
candidate's CHANGED paths (``payload.target_sha256`` equals
``worker_ai_tools_mcp.audit_target_sha256(path)``; the query text is never
matched and a row without ``target_sha256`` counts nothing).  The changed paths
come only from the sealed
review packet, and only when its digest -- recomputed from the bytes read --
equals the receipt's ``packet_sha256``.  A report's ``inspected_files`` may only
corroborate that read: the packet hands the reviewer those exact hashes, so on
their own they prove nothing.

Every function here is total: any failure answers "not measured".
"""

from __future__ import annotations

import hmac
import json
from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import Any

REVIEWER_REQUEST_ID_KEY = "reviewer_request_id"


#: ``verify_audit_ledger`` reasons under which nothing can be re-measured: the
#: overlay rule answers "not measured" and :func:`_measure` consults a seal.
UNVERIFIABLE_LEDGER_REASONS = frozenset({"audit_key_unreadable", "audit_ledger_unreadable"})


def overlay_unreachable_from_verification(verification: Mapping[str, Any]) -> bool:
    """The measured rule, over one ``verify_audit_ledger`` result."""

    if not isinstance(verification, Mapping):
        return False
    if verification.get("reason") in UNVERIFIABLE_LEDGER_REASONS:
        return False
    try:
        unavailable = int(verification.get("candidate_overlay_unavailable_calls") or 0)
        reads = int(verification.get("candidate_overlay_read_successes") or 0)
    except (TypeError, ValueError):
        return False
    return unavailable > 0 and reads == 0


def _from_metadata(metadata: Mapping[str, Any], request_id: str) -> bool:
    """Measure one reviewer request from its sealed request metadata."""

    verification = _verification(metadata, request_id)
    if verification is None:
        return False
    return overlay_unreachable_from_verification(verification)


def _metadata_path(events: Any) -> Any:
    """The newest ``metadata_path`` among a request's events (or one event)."""

    if isinstance(events, Mapping):
        events = [events]
    for event in reversed(list(events)):
        raw = event.get("metadata_path") if isinstance(event, Mapping) else None
        if raw:
            return raw
    return None


def _event_list(events: Any) -> list[Any]:
    """Events as a list: one mapping, or ANY iterable of events (once)."""

    if isinstance(events, Mapping):
        return [events]
    if events is None or isinstance(events, (str, bytes)):
        return []
    try:
        return list(events)
    except TypeError:
        return []


def _sealed_receipt(events: Any) -> Mapping[str, Any] | None:
    """The newest ``quality_review_receipt`` carrying a report, or ``None``."""

    for event in reversed(_event_list(events)):
        receipt = event.get("quality_review_receipt") if isinstance(event, Mapping) else None
        if isinstance(receipt, Mapping) and isinstance(receipt.get("report"), Mapping):
            return receipt
    return None


def _read_metadata(events: Any) -> Mapping[str, Any] | None:
    """The reviewer request's sealed metadata, bounded; ``None`` when unreadable."""

    from .request_metadata_limits import REQUEST_METADATA_MAX_BYTES

    path = _metadata_path(_event_list(events))
    if not path:
        return None
    target = Path(str(path))
    if (
        target.is_symlink()
        or not target.is_file()
        or target.stat().st_size > REQUEST_METADATA_MAX_BYTES
    ):
        return None
    metadata = json.loads(target.read_text(encoding="utf-8"))
    return metadata if isinstance(metadata, Mapping) else None


def _verification(metadata: Mapping[str, Any], request_id: str) -> Mapping[str, Any] | None:
    """``verify_audit_ledger`` over the request's own ledger, or ``None``."""

    from . import worker_ai_tools_mcp

    worker_mcp = metadata.get("worker_mcp")
    if not isinstance(worker_mcp, Mapping):
        return None
    ledger_path = worker_mcp.get("audit_ledger_path")
    key_path = worker_mcp.get("audit_hmac_key_path")
    if not ledger_path or not key_path:
        return None
    verification = worker_ai_tools_mcp.verify_audit_ledger(
        Path(str(ledger_path)),
        Path(str(key_path)),
        task_id=str(metadata["task_id"]),
        runner=str(metadata["runner"]),
        topic=str(metadata["topic"]),
        request_id=str(request_id or metadata.get("request_id") or "") or None,
    )
    return verification if isinstance(verification, Mapping) else None


#: Bound on the audit ledger bytes :func:`_changed_path_reads_measured` reads.
MAX_REVIEWER_AUDIT_LEDGER_BYTES = 64 * 1024 * 1024


def _path_sha256(path: str) -> str:
    from . import worker_ai_tools_mcp as mcp

    return mcp.audit_target_sha256(path)


def _changed_path_reads_measured(
    metadata: Mapping[str, Any] | None,
    request_id: str,
    verification: Mapping[str, Any] | None,
    changed_paths: Iterable[str],
) -> bool:
    """The ledger MEASURED a successful candidate read of a CHANGED path.

    Allowlist only: the ``verify_audit_ledger`` result must be ``ok is True``
    (every line authenticated and well-formed) and must count at least one
    ``candidate_overlay_read_successes``; any other result counts nothing.
    A read is bound to the candidate ONLY by the row's ``target_sha256``
    (``worker_ai_tools_mcp.audit_target_sha256`` of the call's ``target``)
    equalling the digest of one of the sealed changed paths -- the query text
    is never matched, so a query that merely spells a path proves nothing, and
    a row without ``target_sha256`` (older ledgers) counts nothing.  Each
    row is re-authenticated with the owner's HMAC (``_hmac_entry``) and must
    meet the owner's candidate-read rule (``CANDIDATE_READ_MODES`` on the
    candidate overlay or diff authority).
    """

    from . import worker_ai_tools_mcp as mcp

    if not isinstance(verification, Mapping) or verification.get("ok") is not True:
        return False
    try:
        if int(verification.get("candidate_overlay_read_successes") or 0) <= 0:
            return False
    except (TypeError, ValueError):
        return False
    wanted = {_path_sha256(path) for path in changed_paths if isinstance(path, str) and path}
    wanted.discard("")
    if not wanted or not isinstance(metadata, Mapping):
        return False
    worker_mcp = metadata.get("worker_mcp")
    if not isinstance(worker_mcp, Mapping):
        return False
    ledger_raw = worker_mcp.get("audit_ledger_path")
    key_raw = worker_mcp.get("audit_hmac_key_path")
    if not ledger_raw or not key_raw:
        return False
    ledger_path = Path(str(ledger_raw))
    if (
        ledger_path.is_symlink()
        or not ledger_path.is_file()
        or ledger_path.stat().st_size > MAX_REVIEWER_AUDIT_LEDGER_BYTES
    ):
        return False
    key = Path(str(key_raw)).read_bytes()
    identity = (
        str(metadata["task_id"]),
        str(metadata["runner"]),
        str(metadata["topic"]),
    )
    bound_request = str(request_id or metadata.get("request_id") or "") or None
    read_authorities = {"candidate_overlay", mcp.SOURCE_GRAPH_DIFF_AUTHORITY_SOURCE}
    for raw_line in ledger_path.read_bytes().splitlines():
        try:
            entry = json.loads(raw_line.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            continue
        if not isinstance(entry, dict) or entry.get("schema_id") != mcp.AUDIT_ENTRY_SCHEMA_ID:
            continue
        digest = entry.pop("hmac_sha256", None)
        if not isinstance(digest, str) or not hmac.compare_digest(
            mcp._hmac_entry(entry, key), digest
        ):
            continue
        if (
            (str(entry.get("task_id")), str(entry.get("runner")), str(entry.get("topic")))
            != identity
            or (bound_request is not None and str(entry.get("request_id")) != bound_request)
        ):
            continue
        payload = entry.get("payload")
        if (
            entry.get("tool") == "source_graph"
            and entry.get("ok") is True
            and not entry.get("violation")
            and isinstance(payload, Mapping)
            and payload.get("mode") in mcp.CANDIDATE_READ_MODES
            and entry.get("authority_source") in read_authorities
            and payload.get("target_sha256") in wanted
        ):
            return True
    return False


def _candidate_changed_path_hashes(
    metadata: Mapping[str, Any] | None, receipt: Mapping[str, Any]
) -> dict[str, str]:
    """The sealed candidate ``changed_path_hashes`` from the reviewer's packet.

    Read from ``quality_review.packet_path`` (``candidate.changed_paths`` rows
    written by ``quality_reviewer.build_review_packet``).  Fail closed: the
    receipt must carry ``packet_sha256``, the packet must carry its own, and
    the digest RECOMPUTED from the bytes read (the owner's
    ``quality_review._verify_packet_digest``, which never trusts the stored
    field) must equal the receipt's.  Anything else is no evidence.
    """

    from . import quality_review, worker_ai_tools_mcp

    try:
        sealed = receipt.get("packet_sha256") if isinstance(receipt, Mapping) else None
        if not isinstance(sealed, str) or not sealed:
            return {}
        binding = metadata.get("quality_review") if isinstance(metadata, Mapping) else None
        raw = binding.get("packet_path") if isinstance(binding, Mapping) else None
        if not raw:
            return {}
        path = Path(str(raw))
        if (
            path.is_symlink()
            or not path.is_file()
            or path.stat().st_size > worker_ai_tools_mcp.MAX_QUALITY_REVIEW_PACKET_BYTES
        ):
            return {}
        packet = json.loads(path.read_bytes().decode("utf-8"))
        if not isinstance(packet, Mapping) or not packet.get("packet_sha256"):
            return {}
        recomputed = quality_review._verify_packet_digest(packet)
        if not hmac.compare_digest(str(recomputed), sealed):
            return {}
        return packet_changed_path_hashes(packet)
    except Exception:  # noqa: BLE001 -- unreadable hashes are no evidence
        return {}


def packet_changed_path_hashes(packet: Any) -> dict[str, str]:
    """``{path: sha256}`` from a review packet's ``candidate.changed_paths`` rows.

    The one reader of those rows: :func:`_candidate_changed_path_hashes` (the
    fold, over a digest-verified sealed packet) and the submit-time check in
    ``worker_ai_tools_mcp.quality_review_submit`` (over the packet whose digest
    it has just verified) both use it.  Malformed rows are skipped; a packet
    without the section has no changed paths.
    """

    candidate = packet.get("candidate") if isinstance(packet, Mapping) else None
    rows = candidate.get("changed_paths") if isinstance(candidate, Mapping) else None
    hashes: dict[str, str] = {}
    for row in rows if isinstance(rows, list) else ():
        if (
            isinstance(row, Mapping)
            and isinstance(row.get("path"), str)
            and isinstance(row.get("sha256"), str)
        ):
            hashes[row["path"]] = row["sha256"]
    return hashes


def packet_deleted_paths(packet: Any) -> frozenset[str]:
    """Paths a review packet's ``candidate.changed_paths`` lists as deleted.

    NF-2026-03001: a deleted path (the old side of a ``git mv``) is a row whose
    ``sha256`` is null -- :func:`packet_changed_path_hashes` skips it because
    there are no bytes to bind.  The submit-time check reads this set so a
    reviewer may name such a path with ``sha256: null``, and only such a path.
    A path that also carries a hash is not deleted.
    """

    candidate = packet.get("candidate") if isinstance(packet, Mapping) else None
    rows = candidate.get("changed_paths") if isinstance(candidate, Mapping) else None
    return frozenset(
        row["path"]
        for row in (rows if isinstance(rows, list) else ())
        if isinstance(row, Mapping)
        and isinstance(row.get("path"), str)
        and row.get("sha256") is None
        and "sha256" in row
    ) - frozenset(packet_changed_path_hashes(packet))


def request_changed_path_read_measured(
    *,
    audit_ledger_path: Path | None,
    audit_hmac_key_path: Path | None,
    task_id: str,
    runner: str,
    topic: str,
    request_id: str,
    changed_paths: Iterable[str],
) -> bool | None:
    """NF-2026-01061: :func:`_changed_path_reads_measured` for a live request.

    The reviewer's submit tool knows its own ledger, key and identity rather
    than a sealed metadata file, so this builds exactly the metadata shape
    :func:`_verification` and :func:`_changed_path_reads_measured` read and
    calls them -- the same rule, the same ledger reader, no second parser.

    ``None`` means the ledger could not be verified (absent, unreadable,
    tampered): that is the caller's persistence fault to report, not a
    measurement.  Otherwise the answer is whether a successful candidate read
    of one of ``changed_paths`` was measured.
    """

    if audit_ledger_path is None or audit_hmac_key_path is None:
        return None
    metadata: dict[str, Any] = {
        "task_id": str(task_id),
        "runner": str(runner),
        "topic": str(topic),
        "request_id": str(request_id),
        "worker_mcp": {
            "audit_ledger_path": str(audit_ledger_path),
            "audit_hmac_key_path": str(audit_hmac_key_path),
        },
    }
    try:
        verification = _verification(metadata, str(request_id))
    except Exception:  # noqa: BLE001 -- an unverifiable ledger is not measured
        return None
    if (
        not isinstance(verification, Mapping)
        or verification.get("ok") is not True
        or int(verification.get("entries_tampered") or 0) != 0
    ):
        return None
    try:
        return _changed_path_reads_measured(
            metadata, str(request_id), verification, changed_paths
        )
    except Exception:  # noqa: BLE001 -- a read that cannot be measured counts nothing
        return False


def overlay_unreachable(events: Any, request_id: str = "") -> bool:
    """The ONE measurement every caller uses (accept, accept_preview, reuse).

    ``events`` is the reviewer request's event list (a single event mapping, or
    a zero-argument callable returning either, is also accepted so the caller's
    own lookup runs under the same guard).  The metadata path is resolved from
    it here, once, and the bounded metadata read plus the ledger verification
    follow.

    Two facts make a reviewer blind here:

    * NF-2026-02308: the ledger measured refused candidate-overlay calls and no
      successful candidate read.  A missing or unverifiable ledger alone is
      UNKNOWN for this fact, never blind.
    * NF-2026-01039: the sealed ``quality_review_receipt`` on the events holds a
      report with an EMPTY findings list and there is no candidate-bound
      inspection evidence (:func:`quality_evidence.empty_findings_report_unbound`
      over :func:`_changed_path_reads_measured` -- a ledger-measured read of a
      sealed CHANGED path -- with ``inspected_files`` only corroborating it).
      Absent evidence is not a pass.

    Reports with findings, and requests whose events carry no receipt, keep
    the first rule only.  An events lookup that raises is UNKNOWN (not blind).

    NF-2026-01086: once the reviewer's metadata is gone (archived after its own
    auto-accept), the verdict sealed by :func:`record_inspection_seal` while the
    metadata still existed stands, bound to this request and its submission.
    NF-2026-01158: the same holds while the metadata lingers but its audit key
    or ledger is already unreadable, or its sealed changed paths are.  Without
    that seal, or with a verifiable ledger and readable changed paths, the
    measurement above runs.
    """

    try:
        if callable(events):
            events = events()
        # Materialised once: a one-shot iterable must feed both lookups below.
        events = _event_list(events)
    except Exception:  # noqa: BLE001 -- unknown is never blind
        return False
    return _measure(events, str(request_id), consult_seal=True)[0]


#: Event key carrying a :func:`inspection_seal` verdict on a reviewer's events.
INSPECTION_SEAL_KEY = "reviewer_inspection_seal"


def _measure(events: list[Any], request_id: str, *, consult_seal: bool) -> tuple[bool, bool]:
    """``(blind, candidate_reads_measured)`` for one reviewer request.

    The measured rules of :func:`overlay_unreachable`, unchanged.  With
    ``consult_seal`` a reviewer whose re-measurement can no longer verify
    anything takes its sealed verdict when one is bound to this request and
    receipt; otherwise (and always with ``consult_seal`` False, as when sealing)
    the rules run on what is readable, and no metadata means no measured reads.

    "Can no longer verify anything" (NF-2026-01086, NF-2026-01158): the
    metadata is unreadable, the live ledger verification reports
    :data:`UNVERIFIABLE_LEDGER_REASONS` (the finished reviewer's audit key is
    deleted while its metadata lingers), or the sealed changed paths are no
    longer readable.  A verifiable NF-2026-02308 overlay-unreachable result is
    returned before any seal is consulted.  Without a matching seal the
    fail-closed measurement below runs unchanged.
    """

    try:
        receipt = _sealed_receipt(events)
    except Exception:  # noqa: BLE001
        receipt = None
    metadata: Mapping[str, Any] | None
    verification: Mapping[str, Any] | None
    try:
        metadata = _read_metadata(events)
    except Exception:  # noqa: BLE001 -- unreadable metadata is not measured
        metadata = None
    try:
        verification = (
            _verification(metadata, request_id) if metadata is not None else None
        )
    except Exception:  # noqa: BLE001 -- an unverifiable ledger is not measured
        verification = None
    if verification is not None and overlay_unreachable_from_verification(verification):
        return True, False
    if receipt is None:
        return False, False
    try:
        changed_path_hashes = _candidate_changed_path_hashes(metadata, receipt)
    except Exception:  # noqa: BLE001 -- unreadable hashes are no evidence
        changed_path_hashes = {}
    if consult_seal and (
        metadata is None
        or not changed_path_hashes
        or (
            isinstance(verification, Mapping)
            and verification.get("reason") in UNVERIFIABLE_LEDGER_REASONS
        )
    ):
        sealed = _sealed_verdict(events, request_id, receipt)
        if sealed is not None:
            return sealed
    try:
        from . import quality_evidence

        try:
            reads = _changed_path_reads_measured(
                metadata, request_id, verification, changed_path_hashes.keys()
            )
        except Exception:  # noqa: BLE001 -- an unreadable ledger measures nothing
            reads = False
        blind = quality_evidence.empty_findings_report_unbound(
            receipt["report"],
            candidate_reads_measured=reads,
            changed_path_hashes=changed_path_hashes,
        )
        return blind, reads
    except Exception:  # noqa: BLE001 -- an empty report with no evidence
        findings = receipt["report"].get("findings")
        return (isinstance(findings, list) and not findings), False


def _sealed_verdict(events: list[Any], request_id: str, receipt: Mapping[str, Any]) -> tuple[bool, bool] | None:
    """The newest seal bound to THIS request and THIS receipt's submission, or ``None``.

    A seal for another request, another submission, or a malformed verdict is
    no seal: the caller then measures as before, which for archived metadata is
    blind.
    """

    submission_id = str(receipt.get("submission_id") or "")
    if not request_id or not submission_id:
        return None
    for event in reversed(_event_list(events)):
        seal = event.get(INSPECTION_SEAL_KEY) if isinstance(event, Mapping) else None
        if not isinstance(seal, Mapping):
            continue
        if (
            str(seal.get("request_id") or "") != request_id
            or str(seal.get("submission_id") or "") != submission_id
        ):
            continue
        blind = seal.get("blind")
        reads = seal.get("candidate_reads_measured")
        if isinstance(blind, bool) and isinstance(reads, bool):
            return blind, reads
        return None
    return None


def inspection_seal(
    events: Any, request_id: str, receipt: Mapping[str, Any] | None = None
) -> dict[str, Any] | None:
    """The sighted/blind verdict measured NOW for one reviewer, bound to its submission.

    ``None`` when neither the events nor ``receipt`` carry a sealed receipt, or
    there is no request id: there is then no submission to bind the verdict to.

    NF-2026-01117: the reviewer's own ``accepted`` event is the first process
    event that carries its ``quality_review_receipt`` (the finalizers keep it on
    the card), so a caller sealing BEFORE that accept passes the card's receipt.
    A receipt already on the events wins.
    """

    rid = str(request_id or "")
    events = _event_list(events)
    if (
        _sealed_receipt(events) is None
        and isinstance(receipt, Mapping)
        and isinstance(receipt.get("report"), Mapping)
    ):
        events = [*events, {"request_id": rid, "quality_review_receipt": receipt}]
    receipt = _sealed_receipt(events)
    submission_id = str(receipt.get("submission_id") or "") if receipt is not None else ""
    if not rid or not submission_id:
        return None
    blind, reads = _measure(events, rid, consult_seal=False)
    return {
        "request_id": rid,
        "submission_id": submission_id,
        "blind": blind,
        "candidate_reads_measured": reads,
    }


def record_inspection_seal(
    manager: Any,
    request_id: str,
    task_id: str,
    receipt: Mapping[str, Any] | None = None,
) -> bool:
    """Append this reviewer's measured verdict to the process ledger; ``True`` iff appended.

    Called by the review chain while the reviewer's metadata and audit ledger
    still exist, just before the reviewer is accepted (and so archived).  If the
    write fails or is fenced, no seal exists and the archived reviewer stays
    blind, exactly as before.  :func:`overlay_unreachable` consults a seal only
    when the live re-measurement can no longer verify anything: the metadata is
    unreadable, the audit key or ledger is unreadable, or no sealed changed
    paths are readable (NF-2026-01158).

    NF-2026-01117: ``receipt`` is the reviewer card's verified
    ``quality_review_receipt``.  Before the accept no process event carries it,
    so without it no seal was ever written (0 seals over 105 reviewer accepts,
    2026-11-29..12-02) and every clean archived reviewer measured blind.
    """

    append = getattr(manager, "_append_event", None)
    if not callable(append):
        return False
    try:
        seal = _request_inspection_seal(manager, request_id, receipt)
        if seal is None:
            return False
        append(
            {
                "event_type": "reviewer_inspection_sealed",
                "request_id": seal["request_id"],
                "task_id": str(task_id or ""),
                INSPECTION_SEAL_KEY: seal,
            }
        )
        return True
    except Exception:  # noqa: BLE001 -- no seal means blind, as before
        return False


def _request_inspection_seal(
    manager: Any, request_id: str, receipt: Mapping[str, Any] | None
) -> dict[str, Any] | None:
    """:func:`inspection_seal` over the manager's own events for ``request_id``.

    The ONE read path shared by :func:`record_inspection_seal` and
    :func:`request_inspection_blind`. ``None`` when the manager exposes no
    event reader or no submission can be bound; exceptions propagate to the
    caller, which owns the "unknown" answer.
    """

    read = getattr(manager, "_request_events", None)
    if not callable(read):
        return None
    return inspection_seal(read(request_id), request_id, receipt)


def request_inspection_blind(
    manager: Any, request_id: str, receipt: Mapping[str, Any] | None = None
) -> bool:
    """NF-2026-01096: the hub measured this reviewer request as blind, before its accept.

    The verdict :func:`record_inspection_seal` would seal -- the same events,
    the same verified card ``receipt``, the same :func:`_measure` rules -- read
    at the review chain's retirement decision, so a reviewer the ledger proves
    never read the candidate is retired there instead of only being refused
    later by the accept fold. Nothing the report says can set this. Unknown
    (no event reader, no bindable submission, any failure) is never blind.
    """

    try:
        seal = _request_inspection_seal(manager, request_id, receipt)
    except Exception:  # noqa: BLE001 -- unknown is never blind
        return False
    return bool(seal is not None and seal.get("blind") is True)


def stamp_report(
    report: Mapping[str, Any], reviewer_request_id: str, overlay_unreachable: bool
) -> dict[str, Any]:
    """A copy of ``report`` carrying the hub's own reviewer request id.

    Any ``reviewer_request_id`` the model wrote is dropped first.  The id is
    added only for a measured-unreachable reviewer, so every other report is
    passed on exactly as it was.
    """

    stamped = {k: v for k, v in report.items() if k != REVIEWER_REQUEST_ID_KEY}
    if overlay_unreachable and reviewer_request_id:
        stamped[REVIEWER_REQUEST_ID_KEY] = str(reviewer_request_id)
    return stamped


def blind_inputs(
    rows: Iterable[Mapping[str, Any]],
) -> tuple[list[dict[str, Any]], frozenset[str]]:
    """Stamped reports and the measured set, from ``reviewer_evidence`` rows."""

    reports: list[dict[str, Any]] = []
    unreachable: set[str] = set()
    for row in rows:
        receipt = row.get("receipt")
        report = receipt.get("report") if isinstance(receipt, Mapping) else None
        if not isinstance(report, Mapping):
            continue
        request_id = str(row.get("request_id") or "")
        measured = row.get("overlay_unreachable") is True and bool(request_id)
        if measured:
            unreachable.add(request_id)
        reports.append(stamp_report(report, request_id, measured))
    return reports, frozenset(unreachable)
