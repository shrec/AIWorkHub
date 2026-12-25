"""Quality-reviewer launch and prior-findings cluster, extracted from ``ProcessManager``.

``ProcessManager._quality_review_prior_findings``,
``ProcessManager._prepared_quality_review``,
``ProcessManager._ensure_quality_reviewer_card_bound``,
``ProcessManager.launch_quality_reviewer`` and
``ProcessManager.cancel_disposed_reviewer_processes`` are thin delegations to
the functions below (NF-2026-02379: ``process_launcher.py`` sat 9 lines under
its module size ratchet).  The move is byte-for-byte apart from the four-space
dedent a method-to-function move forces; ``self`` is still the
:class:`ProcessManager` instance, so every ``self.`` collaborator and class
constant resolves exactly as before.  Module level collaborators are re-bound
from the ``process_launcher`` module object on entry rather than imported here,
because the test suite monkeypatches that module and a name captured at import
time would leave those patches pointing at code these functions no longer call.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Mapping

__all__ = [
    "CANCEL_DISPOSED_REVIEWER_PROCESSES_SEAM_NAMES",
    "ENSURE_QUALITY_REVIEWER_CARD_BOUND_SEAM_NAMES",
    "LANE_FALLBACK_SCHEMA_ID",
    "LANE_FALLBACK_TASK_SUFFIX",
    "LAUNCH_QUALITY_REVIEWER_SEAM_NAMES",
    "PREPARED_QUALITY_REVIEW_SEAM_NAMES",
    "QUALITY_REVIEW_PRIOR_FINDINGS_SEAM_NAMES",
    "REVIEWER_RUNNER_ROUTE_REFUSED",
    "cancel_disposed_reviewer_processes",
    "ensure_quality_reviewer_card_bound",
    "fold_reviewer_runner",
    "lane_fallback_infrastructure_reason",
    "launch_quality_reviewer",
    "prepared_quality_review",
    "quality_review_prior_findings",
    "relaunch_blocked_reviewer_on_next_lane",
    "run_reviewer_owner_with_lane_fallback",
]

# Each function's complete runtime free-variable set on ``process_launcher``.
# ``Any`` and an annotation-only ``Mapping`` are never evaluated, so they are
# resolved from this module's own imports and are deliberately NOT re-bound.
QUALITY_REVIEW_PRIOR_FINDINGS_SEAM_NAMES: tuple[str, ...] = (
    "Mapping",
    "quality_reviewer",
    "re",
)

PREPARED_QUALITY_REVIEW_SEAM_NAMES: tuple[str, ...] = (
    "_QualityReviewPrepFlight",
    "quality_reviewer",
    "threading",
    "time",
)

ENSURE_QUALITY_REVIEWER_CARD_BOUND_SEAM_NAMES: tuple[str, ...] = (
    "LaunchRejected",
    "_committed_claim_card",
    "_parse_card",
    "_refusal",
    "core",
    "json",
    "quality_review",
    "quality_reviewer",
    "runtime_adapters",
    "task_engine",
)

LAUNCH_QUALITY_REVIEWER_SEAM_NAMES: tuple[str, ...] = (
    "LAUNCH_IMPLEMENTED",
    "LaunchRejected",
    "Mapping",
    "_launch_isolated_mod",
    "_legacy_timeout_fields",
    "_parse_card",
    "core",
    "quality_evidence",
    "quality_review",
    "threading",
)

CANCEL_DISPOSED_REVIEWER_PROCESSES_SEAM_NAMES: tuple[str, ...] = (
    "TERMINAL_PROCESS_STATES",
    "_launch_isolated_mod",
    "_oserror_within",
    "cleanup_deferral",
    "task_store",
)


def quality_review_prior_findings(
    self,
    *,
    target_task_id: str,
    target_request_id: str,
    current_hashes: Mapping[str, str | None],
    source_evidence: Mapping[str, Mapping[str, Any]],
    predecessor_request_id: str,
) -> dict[str, Any] | None:
    """Carry earlier lens findings forward, with a MECHANICAL line status.

    Measured 2026-09-08: 916 of 1,141 reviewer launches target a successor
    candidate, 34.6% of their changed paths are byte-identical to the
    predecessor, and 45 of 73 accepted targets produced zero findings across
    every lens run they ever paid for.  Every one of those rounds re-derived
    judgments the previous round already made and this repository already
    paid for, because the packet said nothing about them.

    The status attached to each finding is decided by comparing the sha256
    of the cited path in THIS candidate against the sha256 of the same path
    in the candidate that finding was written against -- the exact bytes,
    recovered from that request's own ``terminal_review`` event.  Identical
    bytes mean the cited lines still say exactly what the earlier reviewer
    read, so the line numbers carry over unchanged and the finding is the
    strongest available pointer to where to look first.  Different bytes
    mean the line numbers are not transferable and the status says so.

    Nothing here concludes that a finding was FIXED.  ``lines_changed``
    says the bytes moved, not that the defect went away; ``lines_unchanged``
    says they did not move, not that the finding was right.  Both are
    sha256 comparisons, and the judgment stays with the reviewer.

    Returns ``None`` when no earlier receipt for this task can be read --
    the packet then simply carries no prior-review section, exactly as
    before.
    """
    # Every module-level name this function used while it lived in
    # ``process_launcher`` is re-bound here from that exact module object, so a
    # ``monkeypatch.setattr(process_launcher, name, ...)`` seam still reaches the
    # code below.  The list is ``QUALITY_REVIEW_PRIOR_FINDINGS_SEAM_NAMES``.
    from . import process_launcher as _pl

    Mapping = _pl.Mapping
    quality_reviewer = _pl.quality_reviewer
    re = _pl.re

    reports, hashes_by_request = self._prior_reviewer_receipts(
        target_task_id, target_request_id
    )
    if not reports:
        return None

    changed_paths = set(current_hashes)

    def hunk_overlap(path: str, start: int | None, end: int | None) -> bool | None:
        """Does the cited range fall inside a hunk THIS candidate changed?"""
        if start is None:
            return None
        row = source_evidence.get(path)
        segments = row.get("segments") if isinstance(row, Mapping) else None
        if not isinstance(segments, list):
            return None
        last = end if end is not None and end >= start else start
        for segment in segments:
            if not isinstance(segment, Mapping):
                continue
            low = segment.get("changed_start_line")
            high = segment.get("changed_end_line")
            if not isinstance(low, int) or not isinstance(high, int):
                continue
            if start <= high and last >= low:
                return True
        return False

    lenses: dict[str, dict[str, list[dict[str, Any]]]] = {}
    omitted = 0
    for report in reports:
        lens = report["lens"]
        section = lenses.setdefault(lens, {"reports": [], "findings": []})
        if len(section["reports"]) >= quality_reviewer.MAX_PRIOR_REPORTS_PER_LENS:
            omitted += 1
            continue
        prior_hashes = hashes_by_request.get(report["target_request_id"])
        reviewer_request_id = report["reviewer_request_id"]
        if not reviewer_request_id:
            omitted += 1
            continue
        rows: list[dict[str, Any]] = []
        for finding in report["findings"]:
            raw_path = finding.get("path")
            path = str(raw_path) if isinstance(raw_path, str) and raw_path else None
            if path is not None and path not in changed_paths:
                # The packet binds every path-bearing row to this
                # candidate's changed set. A citation outside it is carried
                # without the path rather than dropped, so the judgment
                # still reaches the reviewer and nothing is silently lost.
                path = None
            unchanged = (
                path is not None
                and isinstance(prior_hashes, Mapping)
                and path in prior_hashes
                and prior_hashes[path] is not None
                and prior_hashes[path] == current_hashes.get(path)
            )

            # Line numbers are carried ONLY when the bytes are identical.
            # On changed bytes they are not merely stale, they are
            # misleading -- a number that points at a line the earlier
            # reviewer never read -- so they are withheld outright.
            cited: list[int | None] = []
            for field in ("line_start", "line_end"):
                value = finding.get(field)
                cited.append(
                    value
                    if unchanged
                    and isinstance(value, int)
                    and not isinstance(value, bool)
                    and value >= 1
                    else None
                )
            line_start, line_end = cited
            rows.append(
                {
                    "reviewer_request_id": reviewer_request_id,
                    "finding_id": str(finding.get("id") or ""),
                    "severity": str(finding.get("severity") or "low"),
                    "disposition": str(finding.get("disposition") or "observation"),
                    "actionable": finding.get("actionable") is True,
                    "summary": str(finding.get("summary") or ""),
                    "path": path,
                    "line_start": line_start,
                    "line_end": line_end,
                    "status": "lines_unchanged" if unchanged else "lines_changed",
                    "line_mapping": "identity" if unchanged else "unavailable",
                    "path_in_candidate": path is not None,
                    "overlaps_current_hunk": (
                        hunk_overlap(path, line_start, line_end)
                        if unchanged and path is not None
                        else None
                    ),
                }
            )
        section["reports"].append(
            {
                "reviewer_request_id": reviewer_request_id,
                "reviewer_task_id": report["reviewer_task_id"],
                "reviewer_provider": report["reviewer_provider"],
                "target_request_id": report["target_request_id"],
                "packet_sha256": (
                    report["packet_sha256"]
                    if re.fullmatch(r"[0-9a-f]{64}", report["packet_sha256"])
                    else None
                ),
                "finding_count": len(rows),
            }
        )
        section["findings"].extend(rows)

    for lens, section in lenses.items():
        # A finding on bytes that did not move is the strongest pointer the
        # packet can carry, so it is kept first when the cap bites; an
        # actionable defect outranks an observation after that.
        section["findings"].sort(
            key=lambda row: (
                row["status"] != "lines_unchanged",
                not row["actionable"],
                {"critical": 0, "high": 1, "medium": 2, "low": 3}.get(
                    row["severity"], 4
                ),
                row["finding_id"],
            )
        )
        cap = quality_reviewer.MAX_PRIOR_FINDINGS_PER_LENS
        if len(section["findings"]) > cap:
            omitted += len(section["findings"]) - cap
            section["findings"] = section["findings"][:cap]
        # ``finding_count`` stays the report's TRUE count and is never
        # rewritten to what survived the cap: ``clean`` is derived from it,
        # and a truncated report that reported "clean" would be a lie that
        # tells a reviewer to look away.
    if not any(section["reports"] for section in lenses.values()):
        return None
    return {
        "predecessor_request_id": predecessor_request_id,
        "lenses": lenses,
        "omitted": omitted,
    }


def prepared_quality_review(
    self,
    target_request_id: str,
    target_task_id: str,
    progress: Any | None = None,
) -> dict[str, Any]:
    """Prepare the packet once per exact target, single-flight across lenses.

    Concurrent correctness/security/code_quality reviewers for one target
    previously each observed the same cache miss and rebuilt the heavy
    packet. A per-target single-flight now elects exactly one owner that
    runs ``_build_quality_review_packet``; every other caller waits on a
    bounded condition and reuses the owner's result. The owner's success
    *and* failure propagate truthfully, so a waiter never masks a real
    preparation error with an independent rebuild.

    Each caller's wait is bounded. A caller timeout is truthful but never
    retires a still-running builder: that builder remains authoritative,
    publishes its eventual result, and releases its flight and capacity.

    NF-2026-02709: the waiter and owner waits are progress-gated -- their
    constants are stall windows measured from the build's LAST progress tick,
    bounded by ``_QUALITY_REVIEW_PREP_HARD_CAP_SECONDS`` -- and each of the
    three timeout sites returns its own ``quality_review_preparation_timeout:
    <site>`` error with the elapsed time, last progress phase, active builders
    and whether the build still runs (a later retry then hits the cache).  A
    prepared result carries the build's per-phase seconds.
    """
    # Every module-level name this function used while it lived in
    # ``process_launcher`` is re-bound here from that exact module object, so a
    # ``monkeypatch.setattr(process_launcher, name, ...)`` seam still reaches the
    # code below.  The list is ``PREPARED_QUALITY_REVIEW_SEAM_NAMES``.
    from . import process_launcher as _pl

    _QualityReviewPrepFlight = _pl._QualityReviewPrepFlight
    quality_reviewer = _pl.quality_reviewer
    threading = _pl.threading
    time = _pl.time
    # NF-2026-02709 timeout helpers: an in-body import keeps them body locals,
    # so the free names of this moved body stay exactly its declared seams.
    from .process_launcher_ext import (
        _await_prep_flight,
        _close_prep_phase,
        _prep_timeout_reply,
        _rounded_phase_seconds,
    )

    key = (target_request_id, target_task_id)
    call_started = time.monotonic()
    capacity_deadline = call_started + self._QUALITY_REVIEW_PREP_WAIT_SECONDS
    with self._QUALITY_REVIEW_PREP_CAPACITY:
        while True:
            cache = self.__dict__.setdefault("_quality_review_prepared", {})
            prepared = cache.get(key)
            if prepared is not None:
                return {"ok": True, "prepared": prepared}
            flights = self.__dict__.setdefault("_quality_review_flights", {})
            flight = flights.get(key)
            if flight is not None:
                owner = False
                break
            if (
                self._QUALITY_REVIEW_PREP_ACTIVE_BUILDERS
                < self._QUALITY_REVIEW_PREP_MAX
            ):
                flight = _QualityReviewPrepFlight()
                flights[key] = flight
                type(self)._QUALITY_REVIEW_PREP_ACTIVE_BUILDERS += 1
                owner = True
                break
            now = time.monotonic()
            remaining = capacity_deadline - now
            if remaining <= 0:
                # No flight exists for this key: nothing is building it.
                return _prep_timeout_reply(
                    self,
                    "capacity_wait",
                    None,
                    elapsed_seconds=now - call_started,
                    stall_window_seconds=None,
                    hard_cap_seconds=self._QUALITY_REVIEW_PREP_WAIT_SECONDS,
                    now=now,
                )
            self._QUALITY_REVIEW_PREP_CAPACITY.wait(timeout=remaining)

    if not owner:
        return _await_prep_flight(
            self,
            flight,
            "waiter_wait",
            call_started=call_started,
            stall_window_seconds=self._QUALITY_REVIEW_PREP_WAIT_SECONDS,
            clock=time.monotonic,
        )

    def _record_progress(phase: Any) -> None:
        """Record the phase on the flight, then forward to the caller's callback."""
        now = time.monotonic()
        with flight.condition:
            _close_prep_phase(flight, now)
            flight.last_phase = str(phase)
            flight.last_progress_at = now
        if progress is not None:
            progress(phase)

    def _run_owner_build() -> None:
        try:
            result = self._build_quality_review_packet(
                target_request_id, target_task_id, progress=_record_progress
            )
        except Exception as exc:  # noqa: BLE001 -- propagate owner failure truthfully
            result = {
                "ok": False,
                "error": f"quality_review_target_invalid:{exc}",
            }
        with flight.condition:
            _close_prep_phase(flight, time.monotonic())
            phase_seconds = _rounded_phase_seconds(flight)
        if result.get("ok") and phase_seconds and isinstance(result.get("prepared"), dict):
            # NF-2026-02709: the slow phase stays visible in the prepared result.
            result = {
                **result,
                "prepared": {**result["prepared"], "phase_seconds": phase_seconds},
            }
        if result.get("ok"):
            # NF-2026-01101: never cache, hand out or launch on a packet that
            # names no changed path while the sealed hashes name some.
            built = result.get("prepared")
            built = built if isinstance(built, dict) else {}
            refusal = quality_reviewer.reviewer_packet_changed_paths_refusal(
                built.get("changed_hashes"), built.get("packet")
            )
            if refusal is not None:
                result = {"ok": False, "error": refusal}
        with self._QUALITY_REVIEW_PREP_CAPACITY:
            if result.get("ok"):
                cache = self.__dict__.setdefault("_quality_review_prepared", {})
                cache[key] = result["prepared"]
                while len(cache) > self._QUALITY_REVIEW_PREP_MAX:
                    cache.pop(next(iter(cache)))
            with flight.condition:
                flight.result = result
                flight.done = True
                flight.condition.notify_all()
            flights = self.__dict__.setdefault("_quality_review_flights", {})
            if flights.get(key) is flight:
                flights.pop(key)
                type(self)._QUALITY_REVIEW_PREP_ACTIVE_BUILDERS -= 1
                self._QUALITY_REVIEW_PREP_CAPACITY.notify_all()

    builder = threading.Thread(
        target=_run_owner_build,
        name=f"aiworkhub-reviewer-prep-{target_request_id[:8]}",
        daemon=True,
    )
    try:
        builder.start()
    except Exception as exc:  # noqa: BLE001 -- thread launch can fail at runtime
        result = {
            "ok": False,
            "error": f"quality_review_target_invalid:{exc}",
        }
        with self._QUALITY_REVIEW_PREP_CAPACITY:
            with flight.condition:
                flight.result = result
                flight.done = True
                flight.condition.notify_all()
            flights = self.__dict__.setdefault("_quality_review_flights", {})
            if flights.get(key) is flight:
                flights.pop(key)
                type(self)._QUALITY_REVIEW_PREP_ACTIVE_BUILDERS -= 1
                self._QUALITY_REVIEW_PREP_CAPACITY.notify_all()
        return result
    return _await_prep_flight(
        self,
        flight,
        "owner_build",
        call_started=call_started,
        stall_window_seconds=self._QUALITY_REVIEW_PREP_OWNER_SECONDS,
        clock=time.monotonic,
    )

REVIEWER_RUNNER_ROUTE_REFUSED = "quality_review_runner_route_refused"


def fold_reviewer_runner(core: Any, runner: str) -> tuple[str, str]:
    """The runner spelling ``core.create_task`` stores, and its refusal or ``""``.

    NF-2026-02875: ``core.create_task`` strips the runner and folds it with
    ``core.resolve_create_time_runner`` before storing ``card["runner"]``; this
    applies that exact fold (no second normalizer), so the worker_id form
    ``glm-5.3`` names its stored ``glm_5.3`` card.  A route error -- the slot
    ``create_task`` refuses on -- is returned as a named refusal reason.
    """

    folded, route_error = core.resolve_create_time_runner(str(runner or "").strip())
    if route_error is None:
        return folded, ""
    detail = str(
        route_error.get("stderr") or route_error.get("error") or ""
        if isinstance(route_error, dict) else route_error
    )
    return folded, f"{REVIEWER_RUNNER_ROUTE_REFUSED}:{detail}"[:500]


def ensure_quality_reviewer_card_bound(
    self,
    *,
    request_id: str,
    target_request_id: str,
    target_task_id: str,
    reviewer_task_id: str,

    runner: str,
    adapter_id: str,
    lens: str,
    target_card: dict[str, Any] | None,
    terminalize_on_failure: bool,
    route_downgrade: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Create, claim and bind the exact reviewer card before acknowledgement."""
    # Every module-level name this function used while it lived in
    # ``process_launcher`` is re-bound here from that exact module object, so a
    # ``monkeypatch.setattr(process_launcher, name, ...)`` seam still reaches the
    # code below.  The list is ``ENSURE_QUALITY_REVIEWER_CARD_BOUND_SEAM_NAMES``.
    from . import process_launcher as _pl

    LaunchRejected = _pl.LaunchRejected
    _committed_claim_card = _pl._committed_claim_card
    _parse_card = _pl._parse_card
    _refusal = _pl._refusal
    core = _pl.core
    json = _pl.json
    quality_review = _pl.quality_review
    quality_reviewer = _pl.quality_reviewer
    runtime_adapters = _pl.runtime_adapters
    task_engine = _pl.task_engine

    # NF-2026-02875: fold the runner ONCE, exactly as ``core.create_task``
    # folds it before storing ``card["runner"]`` (``fold_reviewer_runner``), so
    # every comparison below -- create, ``card_identity_mismatch``,
    # ``claim_start_exact``, the claim receipt, terminalize/retain and the
    # reply -- names the stored spelling.  The worker_id form ``glm-5.3`` thus
    # binds its own ``glm_5.3`` card instead of refusing it as a runner
    # mismatch; a genuinely different runner folds to itself and still refuses.
    runner, runner_route_refusal = fold_reviewer_runner(core, runner)
    if runner_route_refusal:
        # ``create_task`` would refuse this identity; nothing was created yet.
        return _refusal.refusal(
            _refusal.refusal_identity(
                request_id=request_id, task_id=reviewer_task_id,
                target_request_id=target_request_id,
                target_task_id=target_task_id, adapter_id=adapter_id,
            ),
            runner_route_refusal,
        )
    worker_adapter_id = str((target_card or {}).get("adapter_id") or "")
    independence = quality_review.resolve_independence_rung(
        worker_provider=runtime_adapters.provider_for_adapter(
            worker_adapter_id
        ),
        reviewer_provider=runtime_adapters.provider_for_adapter(adapter_id),
        worker_model=worker_adapter_id,
        reviewer_model=str(adapter_id or ""),
    )
    created = core.create_task(
        task_id=reviewer_task_id,
        title=quality_reviewer.reviewer_card_title(lens=lens, target_task_id=target_task_id),
        runner=runner,
        topic="quality_review",
        objective=(
            "Review the exact anti-anchored candidate packet and submit "
            f"{lens} findings through the bound reviewer MCP tool."
        ),
        acceptance=[
            "Exactly one authenticated quality_review_submit receipt",
            "No repository mutation",
            quality_review.independence_acceptance_line(independence),
            *(
                [f"Reviewer route downgraded to {runner}: {str(route_downgrade['reason'])[:80]}"]
                if route_downgrade and route_downgrade.get("reason") else []
            ),
        ],
        allowed_writes=[],
        forbidden=[
            "repository_write",
            "worker_rationale_as_evidence",
            "model_supplied_provider_identity",
        ],
        required_outputs=[],
        validation=[],
        priority="high",
        callback_required=True,
        task_type="research",
        read_only=True,
        review_target_task_id=target_task_id,  # NF-2026-01095: target's route
    )
    create_ok = created.get("ok") is True
    create_structured = _refusal.create_receipt_structured(created)
    create_detail = _refusal.reply_detail(created)
    # NF-2026-01993: every non-ok reply names its request, card and adapter.
    ident = _refusal.refusal_identity(
        request_id=request_id, task_id=reviewer_task_id,
        target_request_id=target_request_id,
        target_task_id=target_task_id, adapter_id=adapter_id,
    )

    def _fail(reason: str) -> dict[str, Any]:
        if terminalize_on_failure:
            self._terminalize_reviewer_attempt(
                request_id, reviewer_task_id, runner, adapter_id, reason=reason
            )
        return _refusal.refusal(ident, reason)

    if not create_ok and not create_structured:
        # NF-2026-02622: a reviewer card that ended launch_failed with an auth
        # classification is requeued under the SAME id; any other blocked card
        # falls through to the disposition below, which names its own reason.
        auth_refusal = _refusal.auth_relaunch_requeue_refusal(
            created,
            reviewer_task_id=reviewer_task_id,
            read_card=lambda t: _parse_card(self._show_task(t), t),
            read_errors=(LaunchRejected,),
            ineligible=_refusal.reviewer_auth_relaunch_refusal,
            requeue=_refusal.relaunch_auth_failed_reviewer_card,
        )
        if auth_refusal:
            failed = _fail(auth_refusal)
            core.release_review_wake(target_task_id, failed["error"])
            return failed
    if not create_ok and not create_structured:  # NF-2026-02234: relaunch a requeued card
        failed = quality_reviewer.existing_reviewer_card_failure(
            created, create_detail, _fail, lambda t: _parse_card(self._show_task(t), t),
            (LaunchRejected,), reviewer_task_id, target_task_id, lens=lens, runner=runner)
        if failed is not None:
            core.release_review_wake(target_task_id, failed["error"])  # NF-2026-01095
            return failed

    def _verify_durable(*, require_launch_request: bool) -> dict[str, Any] | None:
        try:
            card = _parse_card(
                self._show_task(reviewer_task_id), reviewer_task_id
            )
        except LaunchRejected as exc:
            return _fail(f"quality_review_card_unreadable:{exc}"[:500])
        mismatch = _refusal.card_identity_mismatch(
            card, runner=runner, request_id=request_id,
            require_launch_request=require_launch_request,
        )
        return _fail(mismatch) if mismatch else None

    durable_error = _verify_durable(require_launch_request=False)
    if durable_error is not None:
        return durable_error
    claim = task_engine.claim_start_exact(
        self.repo,
        reviewer_task_id,
        runner,
        "quality_review",
        request_id=request_id,
    )
    if not claim.get("ok"):
        reason = _refusal.claim_failure_reason(claim)
        contention = task_engine.trusted_claim_contention(
            claim, task_id=reviewer_task_id, request_id=request_id
        )
        if contention is None:
            return _fail(reason)
        # NF-2026-00804: contention defers under the same request identity.
        try:
            retained = self._retain_ambiguous_reviewer_claim_for_reconciliation(
                request_id, reviewer_task_id, runner,
                reason="quality_review_claim_write_contention",
                recovery_state=task_engine.CLAIM_CONTENTION_RECOVERY_STATE,
            )
        except Exception:  # noqa: BLE001 -- an unretained deferral fails closed
            retained = False
        if not retained:
            return _fail(reason)
        return _refusal.retained_refusal(
            ident, reason, claim_recovery_bound=True,
            task_queue_contention=contention,
        )
    try:
        claimed_card = _committed_claim_card(
            claim,
            request_id=request_id,
            task_id=reviewer_task_id,
            runner=runner,
            topic="quality_review",
        )
    except LaunchRejected as receipt_exc:
        try:
            canonical = _parse_card(
                self._show_task(reviewer_task_id), reviewer_task_id
            )
            claimed_card = _committed_claim_card(
                {
                    "ok": True,
                    "returncode": 0,
                    "stdout": json.dumps(canonical),
                },
                request_id=request_id,
                task_id=reviewer_task_id,
                runner=runner,
                topic="quality_review",
            )
        except LaunchRejected as recovery_exc:
            recovery_retained = False
            try:
                recovery_retained = (
                    self._retain_ambiguous_reviewer_claim_for_reconciliation(
                        request_id, reviewer_task_id, runner
                    )
                )
            except Exception:  # noqa: BLE001 -- return stable retry evidence
                recovery_retained = False
            return _refusal.retained_refusal(
                ident, f"quality_review_claim_failed:{receipt_exc}"[:500],
                claim_recovery_bound=recovery_retained,
                claim_recovery_error=str(recovery_exc)[:500],
            )
    claim_epoch = claimed_card.get("claim_epoch")
    binding_persisted = False
    bind_reason = "quality_review_claim_binding_failed:binding_not_persisted"
    if type(claim_epoch) is int and claim_epoch >= 1:
        try:
            binding_persisted = self._bind_reviewer_claim_epoch(
                request_id, claim_epoch
            )
        except Exception as exc:  # noqa: BLE001 -- claim must never be stranded
            binding_persisted = False
            bind_reason = _refusal.binding_failure_reason(exc)
    if not binding_persisted:
        # Terminalize the reservation only after the canonical task release
        # succeeds.  If that CAS/store operation fails, preserving the
        # starting reservation keeps it eligible for the periodic reaper.
        released = task_engine.mark_launch_failed(
            self.repo,
            reviewer_task_id,
            runner,
            reason=bind_reason,
            request_id=request_id,
        )
        if released.get("ok") is not True:
            recovery_bound = False
            if type(claim_epoch) is int and claim_epoch >= 1:
                try:
                    recovery_bound = self._retain_reviewer_claim_for_reconciliation(
                        request_id, reviewer_task_id, claim_epoch
                    )
                except Exception:  # noqa: BLE001 -- report retryable evidence
                    recovery_bound = False
            return _refusal.retained_refusal(
                ident, bind_reason, claim_recovery_bound=recovery_bound,
                release_error=_refusal.reply_detail(released),
            )
        return _fail(bind_reason)
    durable_error = _verify_durable(require_launch_request=True)
    if durable_error is not None:
        return durable_error
    return {
        "ok": True,
        "request_id": request_id,
        "task_id": reviewer_task_id,
        "target_request_id": target_request_id,
        "launch_request_id": request_id,
        "runner": runner,
    }

def launch_quality_reviewer(
    self,
    *,
    target_request_id: str,
    target_task_id: str,
    reviewer_task_id: str,
    runner: str,
    adapter_id: str,
    lens: str,
    model: str | None = None,
    timeout_seconds: int = 1800,
    refuse_live_lens: bool = False,
    target_claim_epoch: str = "",
    hedge_incumbent_request_id: str = "",
    route_downgrade: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Create and launch one independent packet-bound reviewer task.

    Acknowledgement is returned only after the exact reviewer card,
    launch_request_id binding and reservation are durably reconcilable.
    Expensive preparation and provider start still run under one background
    owner so a live uncapped provider is never cancelled by caller timeout.
    Retried calls reconcile the same attempt instead of launching a duplicate.
    """
    # Every module-level name this function used while it lived in
    # ``process_launcher`` is re-bound here from that exact module object, so a
    # ``monkeypatch.setattr(process_launcher, name, ...)`` seam still reaches the
    # code below.  The list is ``LAUNCH_QUALITY_REVIEWER_SEAM_NAMES``.
    from . import process_launcher as _pl

    LAUNCH_IMPLEMENTED = _pl.LAUNCH_IMPLEMENTED
    LaunchRejected = _pl.LaunchRejected
    Mapping = _pl.Mapping
    _launch_isolated_mod = _pl._launch_isolated_mod
    _legacy_timeout_fields = _pl._legacy_timeout_fields
    _parse_card = _pl._parse_card
    core = _pl.core
    quality_evidence = _pl.quality_evidence
    quality_review = _pl.quality_review
    threading = _pl.threading

    if lens not in quality_evidence.JUDGMENT_LENSES:
        return {"ok": False, "error": "quality_review_lens_invalid"}
    # NF-2026-02875: the reservation row, the reviewer card and the claim all
    # carry the one spelling ``core.create_task`` stores, so the retain and
    # terminalize paths that match the reservation's runner still match it.
    runner, runner_route_refusal = fold_reviewer_runner(core, runner)
    if runner_route_refusal:
        return {
            "ok": False, "error": runner_route_refusal,
            "task_id": reviewer_task_id, "target_task_id": target_task_id,
            "adapter_id": adapter_id, "request_created": False,
        }
    try:
        _target_card: dict[str, Any] | None = _parse_card(
            self._show_task(target_task_id), target_task_id
        )
    except LaunchRejected:
        _target_card = None
    _target_verdict = quality_review.assess_reviewer_launch_target(
        target_card=_target_card
    )
    # NF-2026-01845: the explicit manager launch (the tool passes
    # ``refuse_live_lens=True``; the orchestrator's automatic launch never
    # does) may review a validation_failed candidate, so a correction can
    # be judged. NF-2026-02539: an automatic launch may too, but ONLY for a
    # target matching the one shared predicate
    # (``review_orchestrator.reviewable_validation_failed``): sealed, every
    # other gate green, no automatic rework scheduled. Every other automatic
    # launch keeps requiring ``review_ready``.
    from . import review_orchestrator as _review_orchestrator

    if (
        isinstance(_target_card, Mapping)
        and str(_target_card.get("status") or "") == "review"
        and str(_target_card.get("worker_status") or "") == "review"
        and str(_target_card.get("terminal_substatus") or "") == "validation_failed"
        and (
            refuse_live_lens
            or _review_orchestrator.reviewable_validation_failed(_target_card)
        )
    ):
        _target_verdict = {
            **_target_verdict,
            "can_launch": True,
            "fails_at_launch": False,
            "reason": "",
            "target_substatus": "validation_failed",
        }

    def _bind_visible_card(
        request_id: str, *, terminalize_on_failure: bool
    ) -> dict[str, Any]:
        return self._ensure_quality_reviewer_card_bound(
            request_id=request_id,
            target_request_id=target_request_id,
            target_task_id=target_task_id,
            reviewer_task_id=reviewer_task_id,
            runner=runner,
            adapter_id=adapter_id,
            lens=lens,
            target_card=_target_card,
            terminalize_on_failure=terminalize_on_failure,
            # NF-2026-01202: sent only when a forced downgrade was recorded.
            **({"route_downgrade": route_downgrade} if route_downgrade else {}),
        )

    existing = self._live_reviewer_receipt(
        reviewer_task_id,
        target_request_id=target_request_id,
        target_task_id=target_task_id,
        lens=lens,
    )
    if existing is not None:
        if existing.get("ok") is not True:
            return existing
        bound = _bind_visible_card(
            str(existing.get("request_id") or ""),
            terminalize_on_failure=False,
        )
        if bound.get("ok") is not True:
            return bound
        return existing
    if not _target_verdict.get("can_launch"):
        return {
            "ok": False,
            "error": "quality_review_target_not_review_ready",
            "reason": _target_verdict.get("reason"),
            "target_substatus": _target_verdict.get("target_substatus"),
            "fails_at_launch": True, "request_created": False,
        }
    # The named request must be an exact ledger request of the target task
    # BEFORE anything is reserved: the packet build re-checks it, but only
    # on the background owner after an attempt already exists, and a
    # prefix must never reach a reviewer (NF-2026-01748).
    target_refusal = self._exact_quality_review_target_refusal(
        target_request_id, target_task_id
    )
    if target_refusal is not None:
        return {**target_refusal, "request_created": False}
    stale_refusal = _launch_isolated_mod.stale_reviewer_target_refusal(  # NF-2026-02357
        self, target_card=_target_card, target_request_id=target_request_id,
        target_task_id=target_task_id, reviewer_task_id=reviewer_task_id,
    )
    if stale_refusal is not None:
        return stale_refusal
    # The target claim epoch is sealed into the reservation so reuse of a
    # live reviewer is keyed to this exact claim, not merely its request.
    # The caller's epoch is the one that commissioned this review; the
    # card's is only a fallback for callers that name none, because the
    # card can be re-claimed between commissioning and launch.
    caller_epoch = "" if target_claim_epoch is None else str(target_claim_epoch)
    if caller_epoch:
        target_claim_epoch = caller_epoch
    else:
        card_epoch = (
            _target_card.get("claim_epoch")
            if isinstance(_target_card, Mapping) else None
        )
        target_claim_epoch = "" if card_epoch is None else str(card_epoch)
    # NF-2026-01102: the candidate digest this reviewer is bought for. An
    # explicit manager launch (``refuse_live_lens``) always evaluates afresh;
    # automatic scheduling reuses a sealed reviewer only for byte-identical
    # bytes; a digest only one side can prove ("" here) reuses none.
    # (``_review_orchestrator`` is bound once above, at the target gate.)

    target_candidate_sha256 = _review_orchestrator.target_candidate_digest(_target_card)
    reservation = self._reserve_quality_reviewer_attempt(
        reviewer_task_id=reviewer_task_id,
        runner=runner,
        adapter_id=adapter_id,
        target_request_id=target_request_id,
        target_task_id=target_task_id,
        lens=lens,
        model=model,
        timeout_seconds=timeout_seconds,
        refuse_live_lens=refuse_live_lens,
        **({"target_claim_epoch": target_claim_epoch} if target_claim_epoch else {}),
        **({"hedge_incumbent_request_id": hedge_incumbent_request_id}
           if hedge_incumbent_request_id else {}),
        fresh_evaluation=bool(refuse_live_lens),
        target_candidate_sha256=target_candidate_sha256,
    )
    if reservation.get("ok") is not True:
        return reservation
    if reservation.get("reused_existing_reviewer") is True:
        # Another reviewer already owns this exact target and lens; its own
        # card is already bound. Binding THIS reviewer task id to that
        # request would corrupt both, so the reused receipt is returned
        # untouched and no provider is started. Whether one exists at all
        # is decided in exactly one place -- the reservation's own
        # ``existing_lens_reviewer`` call -- so a lens whose only reviewer
        # went blind arrives here with nothing to return (NF-2026-01158).
        return reservation
    request_id = str(reservation["request_id"])
    bound = _bind_visible_card(
        request_id,
        terminalize_on_failure=not bool(reservation.get("already_reserved")),
    )
    if bound.get("ok") is not True:
        return bound
    if reservation.get("already_reserved"):
        return reservation
    # NF-2026-02581: the preparation owner is NOT a daemon thread. A server
    # process that exits right after this deferred reply (stdin EOF on a
    # runtime hot-swap) joins it at interpreter shutdown, so preparation runs
    # to ``provider_spawn_committed`` instead of being killed mid-prep and
    # terminalized as ``reservation_owner_dead``. The wait stays bounded: the
    # owner returns once the provider is committed, or at its own pre-provider
    # launch ceiling (``quality_review_launch_timeout``); a hard-killed owner
    # is still retired by the existing reservation recovery.
    # NF-2026-03183: the non-daemon flag alone is not enough. Interpreter exit
    # closes every thread pool BEFORE it joins non-daemon threads, so a running
    # preparation would fail on the next pool it opens. The thread is therefore
    # started through ``start_work_thread``, whose exit hook joins it first.
    # NF-2026-02712: the same owner thread then relaunches an AUTOMATIC lens
    # once on the next launchable lane when its attempt ended blocked for an
    # infrastructure reason (``run_reviewer_owner_with_lane_fallback``).
    # NF-01729: this module's own function is reached through a body local.
    from . import process_launcher_quality_reviewer as _qr

    # An in-body import keeps the helper a body local, so the free names of
    # this moved body stay exactly its declared seams.
    from .work_threads import start_work_thread

    start_work_thread(threading.Thread(
        target=_qr.run_reviewer_owner_with_lane_fallback,
        kwargs={
            "lane_manager": self,
            "lane_target_card": _target_card,
            "lane_target_claim_epoch": target_claim_epoch,
            "lane_automatic": not refuse_live_lens and not hedge_incumbent_request_id,
            "request_id": request_id,
            "target_request_id": target_request_id,
            "target_task_id": target_task_id,
            "reviewer_task_id": reviewer_task_id,
            "runner": runner,
            "adapter_id": adapter_id,
            "lens": lens,
            "model": model,
            "timeout_seconds": timeout_seconds,
        },
        name=f"aiworkhub-reviewer-{request_id[:8]}",
        daemon=False,
    ))
    # NF-2026-02833: the accept-time host stage starts now, beside this required
    # reviewer (whose owner is already running), on the sealed review_ready
    # candidate -- not at the first accept after every reviewer reported.
    # Never raising; a second lens finds the live marker and starts nothing. It
    # stays on this thread, never a daemon one, so a process exit cannot cut a
    # claimed marker off before its detached stage child is spawned. A
    # validation_failed target is accepted only with a correction, whose own
    # stage accept runs.
    _prestart_repo = getattr(self, "repo", None)
    if (
        _prestart_repo is not None
        and isinstance(_target_card, Mapping)
        and str(_target_card.get("terminal_substatus") or "") != "validation_failed"
    ):
        from . import host_validation_stage as _host_stage

        _host_stage.prestart_with_reviewers(
            _prestart_repo, _target_card, target_request_id, target_task_id
        )
    return {
        "ok": True,
        "launch_implemented": LAUNCH_IMPLEMENTED,
        "launch_enabled": True,
        "request_id": request_id,
        "task_id": reviewer_task_id,
        "runner": runner,
        "topic": "quality_review",
        "adapter_id": adapter_id,
        "model": model,
        "state": "starting",
        "pid": 0,
        "deferred": True,
        "already_reserved": False,
        "launch_request_id": request_id,
        "shell": False,
        **_legacy_timeout_fields(timeout_seconds),
    }

def cancel_disposed_reviewer_processes(
    self,
    reviewer_finalization: Any,
    *,
    rejected_request_id: str = "",
    reason: str = "parent_candidate_rejected",
) -> dict[str, Any]:
    """Cancel every live request bound to a rejected review, exact and stable.

    Only task ids in ``core.reject_review``'s durable ``reviewer_finalization``
    receipt are matched, plus (given ``rejected_request_id``) every other
    non-terminal ledger request whose quality-review binding targets that
    exact request -- a server-launched auto reviewer is never a card child.
    A stable ledger snapshot is required so a racing append cannot hide a
    newly launched reviewer.  NF-2026-01764: the parent reject has already
    committed, so an ``OSError`` from one cancel is never raised or retried;
    it lands in ``cleanup_deferred`` with a ``stage``.  Only
    ``workspace_cleanup`` -- a path under that request's own worktree root,
    e.g. WinError 5 on a held handle -- is left for the storage janitor /
    stranded-worktree recovery.  Any other failure (termination, ledger
    append) is ``reviewer_cancel_failed``, which no janitor recovers.
    """
    # Every module-level name this function used while it lived in
    # ``process_launcher`` is re-bound here from that exact module object, so a
    # ``monkeypatch.setattr(process_launcher, name, ...)`` seam still reaches the
    # code below.  The list is ``CANCEL_DISPOSED_REVIEWER_PROCESSES_SEAM_NAMES``.
    from . import process_launcher as _pl

    TERMINAL_PROCESS_STATES = _pl.TERMINAL_PROCESS_STATES
    _launch_isolated_mod = _pl._launch_isolated_mod
    _oserror_within = _pl._oserror_within
    cleanup_deferral = _pl.cleanup_deferral
    task_store = _pl.task_store

    rows = reviewer_finalization if isinstance(reviewer_finalization, list) else []
    reviewer_task_ids = sorted({
        str(row.get("task_id") or "").strip()
        for row in rows
        if isinstance(row, dict) and str(row.get("task_id") or "").strip()
    })
    target_request_id = str(rejected_request_id or "").strip()
    if not reviewer_task_ids and not target_request_id:
        return {
            "schema_id": "aiworkhub.reviewer_process_cancellation.v1",
            "ok": True,
            "state": "no_bound_reviewers",
            "reviewer_task_ids": [],
            "cancelled": [],
        }

    latest, generation = self._latest_by_request_stable()
    if generation is None:
        return {
            "schema_id": "aiworkhub.reviewer_process_cancellation.v1",
            "ok": False,
            "state": "reconcile_pending",
            "blocked_reason": "process_ledger_snapshot_unproven",
            "reviewer_task_ids": reviewer_task_ids,
            "cancelled": [],
        }

    exact_ids = set(reviewer_task_ids)
    candidates: list[tuple[str, dict[str, Any], str]] = []
    for request_id, event in sorted(latest.items(), key=lambda item: item[0]):
        if not isinstance(event, dict) or str(event.get("state") or "") in TERMINAL_PROCESS_STATES:
            continue
        if str(event.get("task_id") or "") in exact_ids:
            candidates.append((str(request_id), event, "bound_child"))
        elif target_request_id and self._reviewer_launch_target_request_id(
            str(request_id), event
        ) == target_request_id:
            candidates.append((str(request_id), event, "target_request"))

    cancelled: list[dict[str, Any]] = []
    deferred: list[dict[str, Any]] = []
    for request_id, event, match in candidates:
        try:
            outcome = self.cancel(request_id, reason=reason)
        except OSError as exc:
            workspace_root = task_store._request_worktree_path(self.repo, request_id).parent
            if _oserror_within(exc, workspace_root):
                stage, outcome = "workspace_cleanup", {
                    "state": "cleanup_deferred", "blocked_reason": "cleanup_deferred",
                }
            else:
                stage, outcome = "reviewer_cancel_failed", {
                    "state": "cancel_failed", "blocked_reason": "reviewer_cancel_failed",
                }
            deferred.append(cleanup_deferral(exc, f"request:{request_id}", stage=stage))
        cancelled.append({
            "task_id": str(event.get("task_id") or ""),
            "request_id": request_id,
            "match": match,
            "ok": bool(outcome.get("ok")) if isinstance(outcome, dict) else False,
            "state": str(outcome.get("state") or "") if isinstance(outcome, dict) else "",
            "blocked_reason": (
                str(outcome.get("blocked_reason") or "")
                if isinstance(outcome, dict)
                else "cancel_result_invalid"
            ),
        })
    superseded_cards = _launch_isolated_mod.supersede_queued_reviewers(  # NF-2026-02357
        self, latest=latest, candidates=candidates,
        target_request_id=target_request_id, reason=reason,
    )
    return {
        "schema_id": "aiworkhub.reviewer_process_cancellation.v1",
        "ok": all(row["ok"] for row in cancelled)
        and all(row["ok"] for row in superseded_cards),
        "state": "completed",
        "reviewer_task_ids": reviewer_task_ids,
        "cancelled": cancelled,
        **({"superseded_cards": superseded_cards} if superseded_cards else {}),
        **({"cleanup_deferred": deferred} if deferred else {}),
    }


# --- automatic reviewer lane fallback (NF-2026-02712) -----------------------
#
# Seen on a hosted repository: the automatic correctness reviewer of a card whose
# worker ran on the claude runner went to the opencode route and blocked there;
# nothing re-routed it and the manager launched a claude_cli reviewer by hand.
# Relaunching the same lens on the next launchable lane is mechanical, so the
# deferred owner thread does it once.  Everything below fails CLOSED: a ledger
# that cannot be read, a lane that cannot be named or a reason that is not
# plainly infrastructure leaves the blocked attempt exactly as recorded.
LANE_FALLBACK_SCHEMA_ID = "aiworkhub.reviewer_lane_fallback.v1"
# The fallback reviewer's task id is the blocked one's plus this suffix.  The id
# is the durable once-guard: it is derived (never random), so a second pass
# finds the first fallback in the ledger, and a task id that already carries it
# is itself a fallback and is never relaunched again.
LANE_FALLBACK_TASK_SUFFIX = "-lanefb"
_LANE_REASON_LIMIT = 500
_PREPARATION_TIMEOUT_REASON = "quality_review_preparation_timeout"
_LAUNCH_TIMEOUT_REASON = "quality_review_launch_timeout"
_LAUNCH_FAILED_PREFIX = "quality_review_launch_failed:"
# ALLOWLIST: a launch failure is a lane fault only when its detail (the text the
# launcher writes after ``quality_review_launch_failed:`` -- an exception text,
# a launch receipt's ``error`` or ``blocked_reason``) names one of these: the
# executable or spawn was not found, a timeout, a connection or unavailable
# lane, a provider that exited before commit, or a blocked/unlaunchable route
# (the NF-2026-02712 incident).  An empty or unknown detail is NOT a lane fault.
_INFRASTRUCTURE_DETAIL_TOKENS = (
    "not found", "not_found", "notfound", "no such file", "executable",
    "spawn", "timeout", "timed out", "timed_out", "connection", "unavailable",
    "exited before", "exited_before", "provider_exited", "provider_crash",
    "unlaunchable", "route_blocked", "route_refused", "lane_blocked",
)
# A detail naming one of these is a verdict about the candidate, the policy or
# the manager, never about the lane -- even when it also carries an allowlisted
# token (``deepseek_credential_missing:helper_unavailable``) -- so it vetoes.
_NON_INFRASTRUCTURE_DETAIL_TOKENS = (
    "auth", "cancel", "credential", "finding", "not_review_ready", "policy",
    "stale", "supersed", "target_invalid",
)


def lane_fallback_infrastructure_reason(reason: Any) -> bool:
    """Whether a blocked reviewer attempt's reason is a lane/infrastructure failure.

    Only a launch or preparation timeout, or a launch failure whose detail
    names an allowlisted lane fault and no candidate/policy verdict, qualifies.
    Preparation refusals wrap every builder error in
    ``REVIEWER_PREPARATION_REFUSED_REASON_PREFIX``, so the INNER token decides;
    an empty or unrecognised reason is not infrastructure (fail closed).
    """
    from .reviewer_reservation_recovery import (
        REVIEWER_PREPARATION_REFUSED_REASON_PREFIX,
    )

    text = str(reason or "").strip()
    inner = (
        text[len(REVIEWER_PREPARATION_REFUSED_REASON_PREFIX):]
        if text.startswith(REVIEWER_PREPARATION_REFUSED_REASON_PREFIX)
        else text
    )
    if inner.startswith(_PREPARATION_TIMEOUT_REASON) or text.startswith(
        _LAUNCH_TIMEOUT_REASON
    ):
        return True
    if text.startswith(_LAUNCH_FAILED_PREFIX):
        detail = text[len(_LAUNCH_FAILED_PREFIX):].strip().lower()
        if not detail or any(token in detail for token in _NON_INFRASTRUCTURE_DETAIL_TOKENS):
            return False
        return any(token in detail for token in _INFRASTRUCTURE_DETAIL_TOKENS)
    return False


def _lane_attempt(event: Mapping[str, Any], owner_kwargs: Mapping[str, Any]) -> dict[str, str]:
    """The exact route and block reason one reviewer attempt is recorded with."""
    return {
        "request_id": str(owner_kwargs.get("request_id") or ""),
        "task_id": str(owner_kwargs.get("reviewer_task_id") or ""),
        "runner": str(owner_kwargs.get("runner") or event.get("runner") or ""),
        "adapter_id": str(owner_kwargs.get("adapter_id") or event.get("adapter_id") or ""),
        "model": str(owner_kwargs.get("model") or event.get("model") or ""),
        "blocked_reason": str(
            event.get("blocked_reason") or event.get("error") or ""
        )[:_LANE_REASON_LIMIT],
    }


def _record_lane_fallback(
    manager: Any, event: Mapping[str, Any], record: Mapping[str, Any]
) -> bool:
    """Append the attempt's own latest row again, carrying the lane record.

    The row replaces the attempt in the latest-by-request projection, so it
    keeps every identity field and the ``blocked`` state; only ``lane_fallback``
    is added.  A write that fails leaves the attempt exactly as it was.
    """
    try:
        manager._append_event({**dict(event), "lane_fallback": dict(record)})
    except Exception:  # noqa: BLE001 -- recording must never undo the block
        return False
    return True


# --- provider_auth / dead lane veto and one bounded auth relaunch (NF-2026-02855) ---
#
# A fallback must not land on a lane whose provider just failed authentication,
# nor on a lane that has never worked on this host (NF-2026-01171), and a
# fallback that itself dies of provider_auth gets ONE relaunch on the target
# card's own adapter.  All read the process ledger the launcher already holds
# (``manager._latest_by_request``); no new store.  A ledger that cannot be read
# raises to the fail-closed wrapper, and a row whose time cannot be read counts
# as recent.
LANE_AUTH_FAILURE_WINDOW_SECONDS = 3600
# A lane is dead when it has this many failed rows, none showing it ever produced
# a result, and its newest failure is inside the window; after the window one
# attempt is allowed again, so a repaired lane heals by itself.
LANE_DEAD_MIN_FAILURES = 3
LANE_DEAD_WINDOW_SECONDS = 86400
_LANE_FAILURE_STATES = frozenset({"worker_failed", "launch_failed"})
# States beyond the launcher's ``review_ready`` callback class that show a result.
_LANE_SUCCESS_EXTRA_STATES = frozenset({"accepted", "completed", "done"})
# The auth relaunch's task id: the fallback's own id plus "2".  Derived, so it is
# the durable once-guard, and an id carrying it is never relaunched again.
LANE_FALLBACK_AUTH_RETRY_TASK_SUFFIX = LANE_FALLBACK_TASK_SUFFIX + "2"
_PROVIDER_AUTH_FAILURE_CLASS = "provider_auth"
_PROVIDER_AUTH_ERROR_CODE = "authentication_failed"


def lane_provider_auth_failure(row: Any) -> bool:
    """Whether a ledger row is a worker failure typed as a provider authentication one."""
    from .terminal_failure_classification import FAILURE_CLASS_CREDENTIAL

    if not hasattr(row, "get") or row.get("state") != "worker_failed":
        return False
    provider_error = row.get("provider_error")
    sources = [row, provider_error] if hasattr(provider_error, "get") else [row]
    classes = {str(src.get("failure_class") or "").strip().lower() for src in sources}
    codes = {str(src.get("error_code") or "").strip().lower() for src in sources}
    return bool(
        classes & {_PROVIDER_AUTH_FAILURE_CLASS, FAILURE_CLASS_CREDENTIAL}
        or _PROVIDER_AUTH_ERROR_CODE in codes
    )


def _auth_failure_is_recent(
    row: Mapping[str, Any], now: Any, window: float = LANE_AUTH_FAILURE_WINDOW_SECONDS
) -> bool:
    """Whether a row's own time is inside ``window`` seconds of ``now``."""
    from datetime import timezone
    from datetime import datetime as _datetime

    try:
        stamp = _datetime.fromisoformat(str(row.get("timestamp") or "").replace("Z", "+00:00"))
    except ValueError:
        return True  # an unreadable time is never read as old
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=timezone.utc)
    return (now - stamp).total_seconds() <= window


def _lane_row_verdict(row: Mapping[str, Any]) -> str:
    """``success``, ``failure`` or ``neutral`` for one ledger row of a lane.

    A row that shows the lane produced a result (the launcher's ``review_ready``
    callback class, or an accepted/completed/done state) is a success. A
    ``worker_failed`` / ``launch_failed`` row is a failure, and a ``blocked`` row
    only when its typed reason names a lane, infrastructure or credential cause.
    The cause comes from ``terminal_failure_classification``; a rate limit,
    capacity, cancelled or policy row is neutral, as is every other state.
    """
    from . import task_fsm
    from . import terminal_failure_classification as tfc

    state = str(row.get("state") or "").strip().lower()
    if (
        task_fsm.TERMINAL_SUBSTATUS_TO_CALLBACK_CLASS.get(state) == "review_ready"
        or state in _LANE_SUCCESS_EXTRA_STATES
    ):
        return "success"
    if state not in _LANE_FAILURE_STATES and state != "blocked":
        return "neutral"
    provider_error = row.get("provider_error")
    sources = [row, provider_error] if hasattr(provider_error, "get") else [row]

    def _field(*keys: str) -> str:
        for source in sources:
            for key in keys:
                value = source.get(key)
                if isinstance(value, str) and value.strip():
                    return value.strip()
        return ""

    cause = tfc.failure_disposition_from_substatus(
        terminal_substatus=state,
        refusal_kind=_field("refusal_kind", "error_code"),
        reason=_field("blocked_reason", "error", "reason"),
    ).get("cause")
    if cause in {tfc.CAUSE_PROVIDER_CAPACITY, tfc.CAUSE_CANCELLED, tfc.CAUSE_POLICY_BUDGET}:
        return "neutral"
    if state == "blocked":
        lane_cause = cause in {
            tfc.CAUSE_PROVIDER_TRANSIENT, tfc.CAUSE_PROVIDER_CREDENTIAL,
            tfc.CAUSE_SANDBOX_UNSUPPORTED, tfc.CAUSE_TOOLCHAIN_UNAVAILABLE,
            tfc.CAUSE_DEPENDENCY_UNAVAILABLE,
        }
        credential = _field("failure_class").lower() == tfc.FAILURE_CLASS_CREDENTIAL
        return "failure" if lane_cause or credential else "neutral"
    return "failure"


def recent_provider_auth_failed_lanes(manager: Any) -> tuple[frozenset[str], frozenset[str]]:
    """Adapter ids (and runners of rows naming no adapter) the reviewer routing must skip.

    One pass over ``manager._latest_by_request()``. An adapter is returned when
    its provider recently failed authentication (``LANE_AUTH_FAILURE_WINDOW_SECONDS``),
    or when it is dead on this host: at least ``LANE_DEAD_MIN_FAILURES`` failed
    rows, no row showing it ever produced a result, and the newest failure
    inside ``LANE_DEAD_WINDOW_SECONDS`` (after which one attempt is allowed
    again). Runners are only ever returned for the authentication rule.
    """
    from datetime import datetime as _datetime
    from datetime import timezone

    now = _datetime.now(timezone.utc)
    adapters: set[str] = set()
    runners: set[str] = set()
    # adapter -> [failed rows, newest failure inside the window, ever succeeded]
    tally: dict[str, list[Any]] = {}
    for row in manager._latest_by_request().values():
        if not hasattr(row, "get"):
            continue
        adapter = str(row.get("adapter_id") or "")
        if lane_provider_auth_failure(row) and _auth_failure_is_recent(row, now):
            if adapter:
                adapters.add(adapter)
            elif row.get("runner"):
                runners.add(str(row.get("runner")))
        verdict = _lane_row_verdict(row) if adapter else "neutral"
        if verdict == "neutral":
            continue
        entry = tally.setdefault(adapter, [0, False, False])
        if verdict == "success":
            entry[2] = True
        else:
            entry[0] += 1
            entry[1] = entry[1] or _auth_failure_is_recent(row, now, LANE_DEAD_WINDOW_SECONDS)
    adapters.update(
        name for name, (failed, recent, worked) in tally.items()
        if failed >= LANE_DEAD_MIN_FAILURES and recent and not worked
    )
    return frozenset(adapters), frozenset(runners)


def lane_provider_stalled(row: Any) -> bool:
    """Whether a ledger row is a reviewer the supervisor ended as ``provider_stalled``.

    NF-2026-02866. The supervisor ends an editor-bridge request that never left
    ``request_accepted`` as ``timed_out`` carrying ``provider_stalled``; the
    marker is one whole ``:``-separated token of the row's own typed fields.
    """
    from .worker_supervisor import PROVIDER_STALLED_REASON

    if not hasattr(row, "get") or row.get("state") not in {"timed_out", "worker_failed"}:
        return False
    for key in ("stall_reason", "error", "blocked_reason", "failure_class"):
        tokens = {token.strip().lower() for token in str(row.get(key) or "").split(":")}
        if PROVIDER_STALLED_REASON in tokens:
            return True
    return False


def stalled_lanes_for_target(
    manager: Any, target_request_id: str, target_task_id: str
) -> frozenset[tuple[str, str, str]]:
    """``(runner, adapter, model)`` of each reviewer of this target that ended provider_stalled."""
    if not target_request_id or not target_task_id:
        return frozenset()
    routes: set[tuple[str, str, str]] = set()
    for row in manager._latest_by_request().values():
        if not lane_provider_stalled(row):
            continue
        sealed = row.get("quality_review_attempt")
        if not hasattr(sealed, "get") or (
            str(sealed.get("target_request_id") or ""),
            str(sealed.get("target_task_id") or ""),
        ) != (str(target_request_id), str(target_task_id)):
            continue
        routes.add((
            str(row.get("runner") or ""),
            str(row.get("adapter_id") or ""),
            str(row.get("model") or ""),
        ))
    return frozenset(routes)


def _next_launchable_lane(
    manager: Any,
    target_card: Any,
    failed: tuple[str, str, str],
    task_id: str,
    lens: str,
    ranker_errors: list[str] | None = None,
    target_request_id: str = "",
    target_task_id: str = "",
) -> dict[str, str] | None:
    """The next lane to launch the lens on, or ``None`` when none is left.

    Workforce-ranked lanes come first (the failed route and its whole adapter
    are excluded, so the ranker cannot hand the same lane back); the target
    card's own adapter (``claude_cli`` for a claude runner) is the last resort.
    Both go through the orchestrator's own launchability rules, and neither may
    be a lane with a recent provider authentication failure in the ledger, nor
    a lane whose reviewer for this same target ended ``provider_stalled``.
    """
    from . import review_orchestrator as ro

    adapter_id = failed[1]
    auth_adapters, auth_runners = recent_provider_auth_failed_lanes(manager)
    stalled_routes = stalled_lanes_for_target(manager, target_request_id, target_task_id)
    stalled_adapters = frozenset(route[1] for route in stalled_routes if route[1])

    def _auth_failed(runner: str, adapter: str) -> bool:
        return adapter in auth_adapters or runner in auth_runners

    def _stalled(route: tuple[str, str, str]) -> bool:
        return route in stalled_routes or route[1] in stalled_adapters

    ranker_error = ""
    try:
        route = ro.select_reviewer_route(
            manager.repo,
            task_id,
            lens,
            excluded_routes=frozenset({failed}) | stalled_routes,
            excluded_adapters=(
                frozenset({adapter_id} if adapter_id else ())
                | auth_adapters
                | stalled_adapters
            ),
        )
    except Exception as exc:  # noqa: BLE001 -- no ranked lane: try the card's own adapter
        # The fallback stays, but the ranker's fault is named, never silent.
        ranker_error = f"{type(exc).__name__}: {exc}"[:_LANE_REASON_LIMIT]
        if ranker_errors is not None:  # a no_lane outcome names it too
            ranker_errors.append(ranker_error)
        route = None
    if isinstance(route, dict) or hasattr(route, "get"):
        picked = (
            str(route.get("runner") or ""),
            str(route.get("adapter_id") or ""),
            str(route.get("model") or ""),
        )
        if (
            picked[0] and picked[1] and picked != failed and picked[1] != adapter_id
            and not _auth_failed(picked[0], picked[1])
            and not _stalled(picked)
        ):
            return {
                "runner": picked[0], "adapter_id": picked[1], "model": picked[2],
                "source": "workforce_ranked",
            }
    card = target_card if hasattr(target_card, "get") else {}
    own_runner = str(card.get("runner") or "")
    own_adapter = str(card.get("adapter_id") or "")
    if own_runner and own_adapter and own_adapter != adapter_id:
        folded, absent = ro.fold_reviewer_runner(own_runner)
        own_model = str(card.get("model") or "")
        candidate = {"runner": folded, "adapter_id": own_adapter, "model": own_model}
        if (
            not absent
            and not _auth_failed(folded, own_adapter)
            and not _stalled((folded, own_adapter, own_model))
            and not ro.reviewer_route_adapter_refusal(candidate)
        ):
            lane = {**candidate, "source": "target_card_adapter"}
            if ranker_error:
                lane["ranker_error"] = ranker_error
            return lane
    return None


def _relaunch_auth_failed_fallback(
    manager: Any,
    *,
    latest: Mapping[str, Any],
    event: Mapping[str, Any],
    target_card: Any,
    target_claim_epoch: str,
    automatic: bool,
    owner_kwargs: Mapping[str, Any],
) -> dict[str, Any] | None:
    """Relaunch a fallback reviewer that died of provider_auth, once, on the card's adapter.

    The new task id is the fallback's plus ``2``; a ledger row carrying it is the
    spent slot.  Anything unproven (not automatic, not an auth failure, no
    recorded first attempt, no card adapter, the same adapter again) does nothing.
    """
    from . import review_orchestrator as ro

    task_id = str(owner_kwargs.get("reviewer_task_id") or "")
    lens = str(owner_kwargs.get("lens") or "")
    if not automatic or not lane_provider_auth_failure(event):
        return None
    if not task_id.endswith(LANE_FALLBACK_TASK_SUFFIX):
        return None  # only a fallback reviewer is relaunched
    spent = _spent_lane_record(latest, task_id)
    if spent is None:
        return None
    retry_task_id = (
        task_id[: -len(LANE_FALLBACK_TASK_SUFFIX)] + LANE_FALLBACK_AUTH_RETRY_TASK_SUFFIX
    )
    if any(_auth_retry_slot_spent(row, retry_task_id) for row in latest.values()):
        return None  # this lens already spent its auth relaunch, launched or refused
    attempt = _lane_attempt(event, owner_kwargs)
    card = target_card if hasattr(target_card, "get") else {}
    own_runner = str(card.get("runner") or "")
    own_adapter = str(card.get("adapter_id") or "")
    if not own_runner or not own_adapter or own_adapter == attempt["adapter_id"]:
        return None
    folded, absent = ro.fold_reviewer_runner(own_runner)
    candidate = {"runner": folded, "adapter_id": own_adapter, "model": str(card.get("model") or "")}
    auth_adapters, auth_runners = recent_provider_auth_failed_lanes(manager)
    if (
        absent
        or own_adapter in auth_adapters
        or folded in auth_runners
        or ro.reviewer_route_adapter_refusal(candidate)
    ):
        return None
    retry = {"task_id": retry_task_id, **candidate, "source": "target_card_adapter"}
    record = {
        "schema_id": LANE_FALLBACK_SCHEMA_ID,
        "lens": lens,
        "outcome": "auth_retry_launched",
        "failure_class": _PROVIDER_AUTH_FAILURE_CLASS,
        "first_attempt": dict(spent["first_attempt"]),
        "fallback_attempt": attempt,
        "auth_retry_attempt": retry,
    }
    if not _record_lane_fallback(manager, event, record):
        return None
    receipt = launch_quality_reviewer(
        manager,
        target_request_id=str(owner_kwargs.get("target_request_id") or ""),
        target_task_id=str(owner_kwargs.get("target_task_id") or ""),
        reviewer_task_id=retry_task_id,
        runner=candidate["runner"],
        adapter_id=candidate["adapter_id"],
        lens=lens,
        model=candidate["model"] or None,
        timeout_seconds=int(owner_kwargs.get("timeout_seconds") or 1800),
        target_claim_epoch=target_claim_epoch,
    )
    if hasattr(receipt, "get") and receipt.get("ok") is True:
        return record
    refused = {
        **record,
        "outcome": "auth_retry_launch_refused",
        "retry_error": str(
            (receipt.get("error") if hasattr(receipt, "get") else "") or "non_ok_receipt"
        )[:_LANE_REASON_LIMIT],
    }
    _record_lane_fallback(manager, event, refused)
    return refused


def _spent_lane_record(
    latest: Mapping[str, Any], fallback_task_id: str
) -> Mapping[str, Any] | None:
    """The ledger's record of the fallback launched for ``fallback_task_id``."""
    for row in latest.values():
        record = row.get("lane_fallback") if hasattr(row, "get") else None
        attempt = record.get("fallback_attempt") if hasattr(record, "get") else None
        if (
            hasattr(attempt, "get")
            and attempt.get("task_id") == fallback_task_id
            and hasattr(record.get("first_attempt"), "get")
        ):
            return record
    return None


def _auth_retry_slot_spent(row: Any, retry_task_id: str) -> bool:
    """Whether ``row`` is the lens's auth relaunch or records one, launched or refused.

    A refused launch leaves no ``retry_task_id`` row, only the fallback's
    ``lane_fallback`` record naming it; counting that record too keeps the
    periodic recovery pass from retrying a refused launch on every tick.
    """
    if not hasattr(row, "get"):
        return False
    if row.get("task_id") == retry_task_id:
        return True
    record = row.get("lane_fallback")
    retry = record.get("auth_retry_attempt") if hasattr(record, "get") else None
    return hasattr(retry, "get") and retry.get("task_id") == retry_task_id


def relaunch_auth_failed_fallback_for_lens(
    manager: Any,
    *,
    target_card: Any,
    target_task_id: str,
    target_request_id: str,
    target_claim_epoch: str,
    lens: str,
) -> dict[str, Any] | None:
    """Relaunch the lens's provider_auth-dead fallback reviewer, once, from the ledger.

    The owner thread returns at provider commit, long before a fallback that
    dies of provider_auth ends ``worker_failed``, so the periodic review-ready
    recovery pass calls this for each lens still owed.  Every input comes from
    the ledger row itself: the fallback is a row whose task id carries the
    fallback suffix (never the retry suffix), bound to exactly this target
    request, task and lens by its sealed ``quality_review_attempt``.  Only the
    automatic path ever derives a ``-lanefb`` id and records the first attempt
    that ``_relaunch_auth_failed_fallback`` demands, so a hand-launched or hedge
    attempt is never relaunched.  Returns the ``auth_retry_launched`` record, or
    ``None`` when nothing was launched.  A ledger read fault raises to the caller.
    """
    latest = manager._latest_by_request()
    for row in list(latest.values()):
        if not hasattr(row, "get") or row.get("state") != "worker_failed":
            continue
        task_id = str(row.get("task_id") or "")
        if not task_id.endswith(LANE_FALLBACK_TASK_SUFFIX):
            continue  # also excludes the retry id, which ends in the retry suffix
        sealed = row.get("quality_review_attempt")
        if not hasattr(sealed, "get") or (
            str(sealed.get("target_request_id") or ""),
            str(sealed.get("target_task_id") or ""),
            str(sealed.get("lens") or ""),
        ) != (str(target_request_id), str(target_task_id), str(lens)):
            continue
        sealed_epoch = str(sealed.get("target_claim_epoch") or "")
        if sealed_epoch and str(target_claim_epoch or "") and sealed_epoch != str(target_claim_epoch):
            continue  # another claim's reviewer
        if not lane_provider_auth_failure(row):
            continue
        record = _relaunch_auth_failed_fallback(
            manager,
            latest=latest,
            event=row,
            target_card=target_card,
            target_claim_epoch=str(target_claim_epoch or sealed_epoch),
            automatic=True,
            owner_kwargs={
                "request_id": str(row.get("request_id") or ""),
                "target_request_id": str(target_request_id),
                "target_task_id": str(target_task_id),
                "reviewer_task_id": task_id,
                "runner": str(row.get("runner") or ""),
                "adapter_id": str(row.get("adapter_id") or ""),
                "model": str(row.get("model") or ""),
                "lens": str(lens),
                "timeout_seconds": row.get("timeout_seconds") or 1800,
            },
        )
        if hasattr(record, "get") and record.get("outcome") == "auth_retry_launched":
            return dict(record)
    # NF-2026-02866: the same periodic pass also replaces a reviewer the
    # supervisor ended as provider_stalled, through the one lane fallback.
    return relaunch_stalled_reviewer_for_lens(
        manager,
        target_card=target_card,
        target_task_id=target_task_id,
        target_request_id=target_request_id,
        target_claim_epoch=target_claim_epoch,
        lens=lens,
    )


def relaunch_stalled_reviewer_for_lens(
    manager: Any,
    *,
    target_card: Any,
    target_task_id: str,
    target_request_id: str,
    target_claim_epoch: str,
    lens: str,
) -> dict[str, Any] | None:
    """Give a lens whose first reviewer ended ``provider_stalled`` its one fallback lane.

    Reads the ledger only: a first-attempt row (never a ``-lanefb`` id) bound by
    its sealed ``quality_review_attempt`` to exactly this target request, task,
    lens and claim.  The launch is ``relaunch_blocked_reviewer_on_next_lane``'s
    own, so its once-per-lens guard and the stalled-lane veto both apply.
    Returns the lane record it wrote, or ``None`` when nothing was launched.
    """
    latest = manager._latest_by_request()
    for row in list(latest.values()):
        if not lane_provider_stalled(row):
            continue
        task_id = str(row.get("task_id") or "")
        if not task_id or task_id.endswith(LANE_FALLBACK_TASK_SUFFIX):
            continue
        sealed = row.get("quality_review_attempt")
        if not hasattr(sealed, "get") or (
            str(sealed.get("target_request_id") or ""),
            str(sealed.get("target_task_id") or ""),
            str(sealed.get("lens") or ""),
        ) != (str(target_request_id), str(target_task_id), str(lens)):
            continue
        sealed_epoch = str(sealed.get("target_claim_epoch") or "")
        if sealed_epoch and str(target_claim_epoch or "") and sealed_epoch != str(target_claim_epoch):
            continue  # another claim's reviewer
        record = relaunch_blocked_reviewer_on_next_lane(
            manager,
            target_card=target_card,
            target_claim_epoch=str(target_claim_epoch or sealed_epoch),
            automatic=True,
            owner_kwargs={
                "request_id": str(row.get("request_id") or ""),
                "target_request_id": str(target_request_id),
                "target_task_id": str(target_task_id),
                "reviewer_task_id": task_id,
                "runner": str(row.get("runner") or ""),
                "adapter_id": str(row.get("adapter_id") or ""),
                "model": str(row.get("model") or ""),
                "lens": str(lens),
                "timeout_seconds": row.get("timeout_seconds") or 1800,
            },
        )
        if hasattr(record, "get") and record.get("outcome") == "fallback_launched":
            return dict(record)
    return None


def relaunch_blocked_reviewer_on_next_lane(
    manager: Any,
    *,
    target_card: Any,
    target_claim_epoch: str,
    automatic: bool,
    owner_kwargs: Mapping[str, Any],
) -> dict[str, Any] | None:
    """Relaunch a blocked automatic reviewer's lens once, or report it exhausted.

    Returns the lane record it wrote, or ``None`` when nothing was done: the
    attempt is not terminally blocked, was launched by hand or as a hedge, was
    blocked for a reason that is not infrastructure, or its once-per-lens slot
    is already spent.  A blocked FALLBACK attempt is never relaunched; its
    record names both reasons instead.
    """
    request_id = str(owner_kwargs.get("request_id") or "")
    task_id = str(owner_kwargs.get("reviewer_task_id") or "")
    lens = str(owner_kwargs.get("lens") or "")
    latest = manager._latest_by_request()
    event = latest.get(request_id)
    if not request_id or not task_id or not hasattr(event, "get"):
        return None
    if task_id.endswith(LANE_FALLBACK_AUTH_RETRY_TASK_SUFFIX):
        return None  # the one auth relaunch is itself never relaunched
    if event.get("state") == "worker_failed" and task_id.endswith(LANE_FALLBACK_TASK_SUFFIX):
        return _relaunch_auth_failed_fallback(
            manager,
            latest=latest,
            event=event,
            target_card=target_card,
            target_claim_epoch=target_claim_epoch,
            automatic=automatic,
            owner_kwargs=owner_kwargs,
        )
    stalled = lane_provider_stalled(event)  # NF-2026-02866: a stalled lane is a lane fault
    if event.get("state") != "blocked" and not stalled:
        return None
    attempt = _lane_attempt(event, owner_kwargs)
    if task_id.endswith(LANE_FALLBACK_TASK_SUFFIX):
        spent = _spent_lane_record(latest, task_id)
        if spent is None:
            return None
        record = {
            "schema_id": LANE_FALLBACK_SCHEMA_ID,
            "lens": lens,
            "outcome": "exhausted",
            "first_attempt": dict(spent["first_attempt"]),
            "fallback_attempt": attempt,
            "blocked_reasons": [
                str(spent["first_attempt"].get("blocked_reason") or ""),
                attempt["blocked_reason"],
            ],
        }
        _record_lane_fallback(manager, event, record)
        return record
    if not automatic or not (
        stalled or lane_fallback_infrastructure_reason(attempt["blocked_reason"])
    ):
        return None
    fallback_task_id = task_id + LANE_FALLBACK_TASK_SUFFIX
    if any(
        hasattr(row, "get") and row.get("task_id") == fallback_task_id
        for row in latest.values()
    ):
        return None  # this lens already spent its one fallback
    ranker_errors: list[str] = []
    lane = _next_launchable_lane(
        manager,
        target_card,
        (attempt["runner"], attempt["adapter_id"], attempt["model"]),
        fallback_task_id,
        lens,
        ranker_errors=ranker_errors,
        target_request_id=str(owner_kwargs.get("target_request_id") or ""),
        target_task_id=str(owner_kwargs.get("target_task_id") or ""),
    )
    base = {
        "schema_id": LANE_FALLBACK_SCHEMA_ID,
        "lens": lens,
        "first_attempt": attempt,
    }
    if lane is None:
        # Nothing was launched, so the attempt's one ``blocked`` row stays as the
        # owner wrote it; the record is returned for the caller only.
        no_lane = {**base, "outcome": "no_lane"}
        if ranker_errors:
            no_lane["ranker_error"] = ranker_errors[0]
        return no_lane
    fallback = {"task_id": fallback_task_id, **lane}
    if lane.get("ranker_error"):
        base["ranker_error"] = lane["ranker_error"]
    record = {**base, "outcome": "fallback_launched", "fallback_attempt": fallback}
    # The record is written BEFORE the relaunch: the fallback's own owner reads
    # it back to name both reasons if it blocks too.
    if not _record_lane_fallback(manager, event, record):
        return None
    receipt = launch_quality_reviewer(
        manager,
        target_request_id=str(owner_kwargs.get("target_request_id") or ""),
        target_task_id=str(owner_kwargs.get("target_task_id") or ""),
        reviewer_task_id=fallback_task_id,
        runner=lane["runner"],
        adapter_id=lane["adapter_id"],
        lens=lens,
        model=lane["model"] or None,
        timeout_seconds=int(owner_kwargs.get("timeout_seconds") or 1800),
        target_claim_epoch=target_claim_epoch,
    )
    if hasattr(receipt, "get") and receipt.get("ok") is True:
        return record
    refused = {
        **base,
        "outcome": "fallback_launch_refused",
        "fallback_attempt": fallback,
        "fallback_error": str(
            (receipt.get("error") if hasattr(receipt, "get") else "") or "non_ok_receipt"
        )[:_LANE_REASON_LIMIT],
    }
    _record_lane_fallback(manager, event, refused)
    return refused


def run_reviewer_owner_with_lane_fallback(
    *,
    lane_manager: Any,
    lane_target_card: Any,
    lane_target_claim_epoch: str,
    lane_automatic: bool,
    **owner_kwargs: Any,
) -> None:
    """Run the deferred reviewer owner, then give a blocked lens its one fallback.

    ``owner_kwargs`` are exactly the arguments of
    ``ProcessManager._launch_reserved_quality_reviewer``; that owner runs
    unchanged, and its own failure handling is untouched.  The fallback step
    never raises: any fault leaves the attempt as the owner recorded it.
    """
    lane_manager._launch_reserved_quality_reviewer(**owner_kwargs)
    try:
        relaunch_blocked_reviewer_on_next_lane(
            lane_manager,
            target_card=lane_target_card,
            target_claim_epoch=lane_target_claim_epoch,
            automatic=lane_automatic,
            owner_kwargs=owner_kwargs,
        )
    except Exception:  # noqa: BLE001 -- fail closed: the blocked attempt stands
        return
