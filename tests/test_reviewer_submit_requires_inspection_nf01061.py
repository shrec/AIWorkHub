"""NF-2026-01061: a reviewer cannot seal a report it never inspected.

Measured 2026-11-30: two correctness reviewers handed their packet inline
submitted in three turns without one Source Graph call.  One sent
``findings=[]`` (blind under NF-2026-01039), the other one low observation with
no ``inspected_files`` (blind under NF-2026-01056); the accept fold refused
``reviewer_could_not_inspect:correctness`` after the supplemental round was
spent, while ``accept_preview`` said ``blocked=false``.

* ``quality_review_submit`` refuses such a report with a retryable
  ``inspection_required`` that names the changed paths and the next call, and
  seals nothing -- measured from the reviewer's own HMAC ledger by the fold's
  own rule (``reviewer_hub_inspection._changed_path_reads_measured``).
* An all-``process_limit`` report is accepted without a read.
* The inline prompt says the packet is not inspection evidence.
* ``accept_preview``'s blind-lens prediction carries the fold's candidate
  binding, so both refuse the same lens.
"""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path
from typing import Any

import pytest

from aiworkhub import process_launcher_accept_review as par
from aiworkhub import quality_evidence as qe
from aiworkhub import quality_reviewer
from aiworkhub import reviewer_hub_inspection as rhi
from aiworkhub import worker_ai_tools_mcp as mcp

TOOL = "quality_review_submit"
REQUEST_ID = "b" * 32


def _contract() -> Any:
    path = Path(__file__).with_name("test_quality_reviewer_contract.py")
    spec = importlib.util.spec_from_file_location("_nf01061_qr_contract", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="module")
def packet() -> dict[str, Any]:
    return _contract()._packet()


def _changed(packet: dict[str, Any]) -> dict[str, str]:
    hashes = rhi.packet_changed_path_hashes(packet)
    assert hashes, "the contract packet must name changed paths"
    return hashes


def _ctx(tmp_path: Path, packet: dict[str, Any]) -> mcp.WorkerToolContext:
    packet_path = tmp_path / "review_packet.json"
    packet_path.write_text(json.dumps(packet), encoding="utf-8")
    ledger = tmp_path / "audit.jsonl"
    ledger.write_text("", encoding="utf-8")
    key = tmp_path / "audit.key"
    key.write_bytes(b"k" * 32)
    return mcp.WorkerToolContext(
        task_id="REVIEW_TASK_NF01061",
        runner="claude_cli",
        topic="quality_review",
        request_id=REQUEST_ID,
        repo=tmp_path,
        authority_repo=tmp_path,
        source_graph_targets=(),
        session_topic="quality_review",
        audit_ledger_path=ledger,
        audit_hmac_key_path=key,
        quality_review_packet_path=packet_path,
    )


@pytest.fixture
def servable(monkeypatch: pytest.MonkeyPatch) -> None:
    """The prewarmed candidate overlay is servable to this reviewer."""

    monkeypatch.setattr(mcp, "_candidate_source_graph_binding", lambda ctx: object())


def _verify(ctx: mcp.WorkerToolContext) -> dict[str, Any]:
    assert ctx.audit_ledger_path is not None and ctx.audit_hmac_key_path is not None
    return mcp.verify_audit_ledger(
        ctx.audit_ledger_path,
        ctx.audit_hmac_key_path,
        task_id=ctx.task_id,
        runner=ctx.runner,
        topic=ctx.topic,
        request_id=ctx.request_id,
    )


def _read(ctx: mcp.WorkerToolContext, target: str, *, mode: str = "diff") -> None:
    """Record one authenticated successful candidate read, as source_graph does."""

    assert mcp._append_audit(
        ctx,
        tool="source_graph",
        ok=True,
        cache_hit=False,
        hit_count=1,
        bytes_returned=10,
        authority_source="candidate_overlay",
        authority_state="quality_review_readonly",
        payload={"mode": mode, "target_sha256": mcp.audit_target_sha256(target)},
    )


def _observation() -> dict[str, Any]:
    return {
        "id": "obs-1",
        "severity": "low",
        "disposition": "observation",
        "summary": "the helper could name its bound",
        "evidence": "src/aiworkhub/core.py:7",
        "path": "src/aiworkhub/core.py",
        "line_start": 7,
        "line_end": 7,
    }


def _process_limit() -> dict[str, Any]:
    return {
        "id": "pl-1",
        "severity": "low",
        "disposition": "process_limit",
        "summary": "the candidate overlay could not be read",
        "evidence": "check:pytest",
        "check_id": "pytest",
    }


def _submit(
    ctx: mcp.WorkerToolContext, packet: dict[str, Any], findings: list, **kw: Any
) -> dict[str, Any]:
    return mcp.quality_review_submit(
        ctx,
        packet_sha256=str(packet["packet_sha256"]),
        lens="correctness",
        findings=findings,
        **kw,
    )


def _sealed(ctx: mcp.WorkerToolContext) -> list[dict[str, Any]]:
    return list(_verify(ctx).get("verified_payloads") or [])


# ---------------------------------------------------------------------------
# quality_review_submit
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("findings", [[], [_observation()]], ids=["empty", "observation"])
def test_uninspected_report_is_refused_and_nothing_is_sealed(
    tmp_path: Path, packet: dict[str, Any], servable: None, findings: list
) -> None:
    ctx = _ctx(tmp_path, packet)
    result = _submit(ctx, packet, findings)

    assert result["ok"] is False
    assert result["status"] == "inspection_required"
    assert result["retryable"] is True and result["terminal"] is False
    assert result["sealed"] is False
    assert result["changed_paths"] == sorted(_changed(packet))
    nxt = result["next_call"]
    assert nxt["tool"] == "aiworkhub_worker_source_graph_query"
    assert nxt["mode"] == "diff"
    assert nxt["target"] in _changed(packet)
    assert "aiworkhub_worker_source_graph_query" in result["instruction"]
    assert _sealed(ctx) == []
    # Nothing was charged against the correction budget either.
    assert mcp._spent_submit_attempts(ctx, TOOL) == 0


@pytest.mark.parametrize("findings", [[], [_observation()]], ids=["empty", "observation"])
def test_same_report_is_accepted_once_a_changed_path_read_is_measured(
    tmp_path: Path, packet: dict[str, Any], servable: None, findings: list
) -> None:
    ctx = _ctx(tmp_path, packet)
    assert _submit(ctx, packet, findings)["status"] == "inspection_required"

    _read(ctx, sorted(_changed(packet))[0])
    result = _submit(ctx, packet, findings)

    assert result["ok"] is True, result
    assert result["durable"] is True
    assert len(_sealed(ctx)) == 1


def test_measurement_is_the_folds_own_rule(
    tmp_path: Path, packet: dict[str, Any]
) -> None:
    ctx = _ctx(tmp_path, packet)
    kwargs: dict[str, Any] = dict(
        audit_ledger_path=ctx.audit_ledger_path,
        audit_hmac_key_path=ctx.audit_hmac_key_path,
        task_id=ctx.task_id,
        runner=ctx.runner,
        topic=ctx.topic,
        request_id=ctx.request_id,
        changed_paths=sorted(_changed(packet)),
    )
    assert rhi.request_changed_path_read_measured(**kwargs) is False
    # A read of some OTHER path, or a non-read mode, counts nothing.
    _read(ctx, "src/aiworkhub/unrelated.py")
    _read(ctx, sorted(_changed(packet))[0], mode="focus")
    assert rhi.request_changed_path_read_measured(**kwargs) is False
    _read(ctx, sorted(_changed(packet))[0], mode="file")
    assert rhi.request_changed_path_read_measured(**kwargs) is True
    # ...which is literally _changed_path_reads_measured over the same ledger.
    metadata = {
        "task_id": ctx.task_id,
        "runner": ctx.runner,
        "topic": ctx.topic,
        "request_id": ctx.request_id,
        "worker_mcp": {
            "audit_ledger_path": str(ctx.audit_ledger_path),
            "audit_hmac_key_path": str(ctx.audit_hmac_key_path),
        },
    }
    assert rhi._changed_path_reads_measured(
        metadata, ctx.request_id, _verify(ctx), sorted(_changed(packet))
    ) is True
    # An absent ledger is unknown, never a measurement.
    assert rhi.request_changed_path_read_measured(
        **{**kwargs, "audit_ledger_path": None}
    ) is None


def test_all_process_limit_report_is_accepted_without_a_read(
    tmp_path: Path, packet: dict[str, Any], servable: None
) -> None:
    ctx = _ctx(tmp_path, packet)
    result = _submit(ctx, packet, [_process_limit()])
    assert result["ok"] is True, result
    assert len(_sealed(ctx)) == 1


def test_refusal_is_bounded_then_the_fold_decides(
    tmp_path: Path, packet: dict[str, Any], servable: None
) -> None:
    ctx = _ctx(tmp_path, packet)
    for _ in range(mcp.QUALITY_REVIEW_SUBMIT_MAX_INSPECTION_REFUSALS):
        assert _submit(ctx, packet, [])["status"] == "inspection_required"
    sealed = _submit(ctx, packet, [])
    assert sealed["ok"] is True, sealed
    # The sealed empty report is still blind at the fold: no rule was weakened.
    report = _sealed(ctx)[0]["report"]
    assert qe.empty_findings_report_unbound(
        report, candidate_reads_measured=False, changed_path_hashes=_changed(packet)
    ) is True


def test_no_refusal_when_the_overlay_cannot_be_served(
    tmp_path: Path, packet: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    def unavailable(ctx: Any) -> Any:
        raise mcp.WorkerToolError("quality_review_candidate_source_graph_unavailable")

    monkeypatch.setattr(mcp, "_candidate_source_graph_binding", unavailable)
    ctx = _ctx(tmp_path, packet)
    assert _submit(ctx, packet, [])["ok"] is True


def test_supervisor_ingest_is_not_refused(
    tmp_path: Path, packet: dict[str, Any], servable: None
) -> None:
    ctx = _ctx(tmp_path, packet)
    object.__setattr__(ctx, "_supervisor_owned", True)
    assert mcp._candidate_inspection_refusal(
        ctx, TOOL, packet=packet, findings=[]
    ) is None


def test_inspected_files_are_sealed_report_level_and_bound_to_the_candidate(
    tmp_path: Path, packet: dict[str, Any], servable: None
) -> None:
    ctx = _ctx(tmp_path, packet)
    path, digest = sorted(_changed(packet).items())[0]
    _read(ctx, path)
    result = _submit(
        ctx, packet, [_observation()], inspected_files=[{"path": path, "sha256": digest}]
    )
    assert result["ok"] is True, result
    report = _sealed(ctx)[0]["report"]
    assert report[qe.REVIEWER_INSPECTED_FILES_KEY] == [{"path": path, "sha256": digest}]
    assert qe.reviewer_report_unbound_to_candidate(report, _changed(packet)) is False


@pytest.mark.parametrize(
    "rows, reason",
    [
        ("src/aiworkhub/core.py", "quality_review_inspected_files_not_a_list"),
        ([{"path": "src/other.py", "sha256": "a" * 64}], "_0_not_a_changed_path"),
        ([{"path": "src/aiworkhub/core.py", "sha256": "f" * 64}], "_0_sha256_mismatch"),
        ([{"path": "src/aiworkhub/core.py"}], "_0_shape_invalid"),
    ],
)
def test_contradicting_inspected_files_are_refused_before_sealing(
    tmp_path: Path, packet: dict[str, Any], rows: Any, reason: str
) -> None:
    ctx = _ctx(tmp_path, packet)
    result = _submit(ctx, packet, [_observation()], inspected_files=rows)
    assert result["ok"] is False
    assert result["reason"].endswith(reason)
    assert _sealed(ctx) == []


# ---------------------------------------------------------------------------
# build_review_prompt: the inline transport says the packet is not inspection.
# ---------------------------------------------------------------------------
def test_inline_prompt_requires_a_changed_path_read_and_inspected_files(
    packet: dict[str, Any],
) -> None:
    prompt = quality_reviewer.build_review_prompt(packet, lens="correctness")
    instruction = quality_reviewer.INLINE_PACKET_INSPECTION_INSTRUCTION
    assert instruction in prompt
    assert prompt.index(instruction) < prompt.index("QUALITY_REVIEW_PACKET: ")
    assert "not inspection evidence" in instruction
    assert "aiworkhub_worker_source_graph_query" in instruction
    assert "BEFORE you submit" in instruction
    assert "inspected_files" in instruction
    assert "inspection_required" in instruction
    # The older review-surface rule no longer contradicts it: the workspace is
    # not "only for diff_complete=false hunks" -- one changed-path read is
    # required even when every hunk is complete.
    surface = quality_reviewer.HUNK_REVIEW_SURFACE_INSTRUCTION
    assert surface in prompt
    assert "Open the workspace only for hunks" not in prompt
    assert "required even when every hunk is complete (diff_complete true)" in surface
    assert "Beyond that one read, open the workspace only for hunks" in surface
    assert "plus the one changed-path read required before submit" in prompt


def test_file_transport_prompt_does_not_carry_the_inline_line(
    tmp_path: Path, packet: dict[str, Any]
) -> None:
    prompt = quality_reviewer.build_review_prompt(
        packet,
        lens="correctness",
        packet_file=str(tmp_path / "packet.json"),
        packet_root=tmp_path,
    )
    assert quality_reviewer.INLINE_PACKET_INSPECTION_INSTRUCTION not in prompt


# ---------------------------------------------------------------------------
# accept_preview and the fold agree on the candidate binding.
# ---------------------------------------------------------------------------
_HASHES = {"src/mod.py": "a" * 64}


def _report(**extra: Any) -> dict[str, Any]:
    return {
        "lens": qe.LENS_CORRECTNESS,
        "provider": "claude_cli",
        "read_only": True,
        "can_mutate_repo": False,
        "findings": [
            {
                "id": "obs-1",
                "severity": qe.SEVERITY_LOW,
                "disposition": "observation",
                "summary": "an observation with no inspected_files",
                "evidence": "src/mod.py:3",
            }
        ],
        **extra,
    }


def _row(report: dict[str, Any]) -> dict[str, Any]:
    return {
        "task_id": "T-rq",
        "lens": qe.LENS_CORRECTNESS,
        "packet_sha256": "c" * 64,
        "terminal_substatus": "review_ready",
        "receipt": {"report": report},
        "request_id": "rq-obs",
        "state": "review_ready",
        "usable": True,
        "attempt_count": 1,
        "running": False,
        "running_request_id": "",
        "state_unknown": False,
        "state_unknown_cause": "",
    }


def _fold_blind_lenses(
    report: dict[str, Any], other_candidate_digests: Any = None
) -> set[str]:
    verdict = qe.fold_quality_verdict(
        [],
        risk_profile=qe.resolve_risk_profile(qe.RISK_MEDIUM),
        reviewer_reports=[report],
        combined_tree_checks=[
            qe.EvidenceCheck(
                check_id="union-tests", kind="test", status=qe.STATUS_PASSED, summary=""
            )
        ],
        candidate_changed_path_hashes=_HASHES,
        other_candidate_digests=other_candidate_digests,
    )
    prefix = "reviewer_could_not_inspect:"
    return {
        item[len(prefix):]
        for item in verdict["blocking_evidence"]
        if isinstance(item, str) and item.startswith(prefix)
    }


def _preview_blind_lenses(report: dict[str, Any]) -> set[str]:
    fold = par.fold_accept_blockers(
        reviewers=[_row(report)],
        reviewer_request_ids=None,
        risk_profile=qe.resolve_risk_profile(qe.RISK_MEDIUM),
        terminal_substatus="review_ready",
        candidate_changed_path_hashes=_HASHES,
    )
    return {
        b["lens"] for b in fold["blockers"] if b["kind"] == "reviewer_could_not_inspect"
    }


def test_preview_predicts_reviewer_could_not_inspect_for_an_unbound_observation() -> None:
    report = _report()
    preview = _preview_blind_lenses(report)
    assert preview == {qe.LENS_CORRECTNESS}
    assert preview == _fold_blind_lenses(report)
    assert par._blind_reviewer_lenses(
        [_row(report)], candidate_changed_path_hashes=_HASHES
    ) == {qe.LENS_CORRECTNESS}


def test_preview_and_fold_agree_when_inspected_files_bind_the_report() -> None:
    bound = _report(
        **{qe.REVIEWER_INSPECTED_FILES_KEY: [{"path": "src/mod.py", "sha256": "a" * 64}]}
    )
    assert _preview_blind_lenses(bound) == _fold_blind_lenses(bound) == set()


def test_preview_without_the_binding_keeps_the_old_rule() -> None:
    assert par._blind_reviewer_lenses([_row(_report())]) == set()


# ---------------------------------------------------------------------------
# The real accept_preview path: the hashes and the cross-candidate digests it
# hands the fold are the ones accept_review hands fold_quality_verdict.
# ---------------------------------------------------------------------------
_PREDECESSOR_KEY = "T-0:R-0"


def _drive_accept_preview(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    report: dict[str, Any],
    digests: dict[str, frozenset[str]],
) -> tuple[dict[str, Any], dict[str, Any], list[dict[str, Any]], dict[str, Any]]:
    """Run ``par.accept_preview`` itself over one sealed reviewer row.

    Only its I/O edges are stubbed (task lookup, ledger rows, store read); the
    fold, the blind classifier and the preview's own argument plumbing are real.
    """

    evidence = {"changed_paths": sorted(_HASHES), "changed_path_hashes": dict(_HASHES)}
    card = {
        "task_id": "T-1",
        "risk_tier": "medium",
        "terminal_review": {"substatus": "review_ready", "evidence": evidence},
    }
    row = _row(report)
    row["receipt"] = {
        "report": report,
        "target": {"task_id": "T-0", "request_id": "R-0"},
    }

    class _Manager:
        repo = tmp_path

        def _show_task(self, task_id: str) -> dict[str, Any]:
            return {"returncode": 0, "stdout": json.dumps(card)}

        def _context_write_intent_snapshot(self, request_id: str) -> dict[str, Any]:
            return {"ok": True, "counts": {"pending": 0}}

    digest_calls: list[dict[str, Any]] = []

    def _digests(
        repo: Any, *, current_candidates: Any, providers: Any, **_binding: Any
    ) -> Any:
        digest_calls.append(
            {"current_candidates": set(current_candidates), "providers": list(providers)}
        )
        return digests

    fold_kwargs: dict[str, Any] = {}
    real_fold = par.fold_accept_blockers

    def _spy_fold(**kwargs: Any) -> dict[str, Any]:
        fold_kwargs.update(kwargs)
        return real_fold(**kwargs)

    monkeypatch.setattr(par, "accept_in_flight", lambda *a, **k: None)
    monkeypatch.setattr(par, "accept_reviewer_rows", lambda *a, **k: ([row], {}))
    monkeypatch.setattr(par, "bound_finding_dispositions", lambda *a, **k: [])
    monkeypatch.setattr(par, "queued_reviewer_actions", lambda *a, **k: {})
    monkeypatch.setattr(par, "accept_gate_blockers", lambda *a, **k: [])
    monkeypatch.setattr(par, "_base_ci_advisory", lambda repo: {})
    monkeypatch.setattr(par, "_store_other_candidate_report_digests", _digests)
    monkeypatch.setattr(par, "fold_accept_blockers", _spy_fold)

    preview = par.accept_preview(_Manager(), "R-1", "T-1")
    assert preview["ok"] is True and preview["evaluated"] is True, preview
    return preview, fold_kwargs, digest_calls, evidence


def _preview_blind(preview: dict[str, Any]) -> set[str]:
    return {
        b["lens"] for b in preview["blockers"] if b["kind"] == "reviewer_could_not_inspect"
    }


def test_accept_preview_end_to_end_blocks_where_the_fold_blocks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    report = _report()  # one observation, no inspected_files
    preview, fold_kwargs, digest_calls, evidence = _drive_accept_preview(
        tmp_path, monkeypatch, report, {}
    )

    assert preview["blocked"] is True
    assert _preview_blind(preview) == {qe.LENS_CORRECTNESS}
    assert any(
        b.get("error") == f"reviewer_could_not_inspect:{qe.LENS_CORRECTNESS}"
        for b in preview["blockers"]
    )
    # accept_review's ``stored_hashes`` is ``evidence.get("changed_path_hashes")``
    # handed to fold_quality_verdict as ``dict(stored_hashes)``: the preview
    # reads the same key of the same evidence and hands the fold the same map.
    assert dict(fold_kwargs["candidate_changed_path_hashes"]) == dict(
        evidence["changed_path_hashes"]
    )
    assert _preview_blind(preview) == _fold_blind_lenses(
        report, other_candidate_digests={}
    )
    # The cross-candidate digests come from the same store read accept_review
    # makes, over the same inputs: this candidate's key plus every selected
    # receipt's candidate key, and those reports' providers.
    assert digest_calls == [
        {"current_candidates": {"T-1:R-1", _PREDECESSOR_KEY}, "providers": ["claude_cli"]}
    ]
    assert fold_kwargs["other_candidate_digests"] == {}


def test_accept_preview_applies_the_cross_candidate_digest_rule(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Bound to the candidate, so only the digest rule can blind it.
    bound = _report(
        **{qe.REVIEWER_INSPECTED_FILES_KEY: [{"path": "src/mod.py", "sha256": "a" * 64}]}
    )
    digests = {"claude_cli": frozenset({qe.reviewer_report_body_digest(bound)})}

    clean, _kw, _calls, _ev = _drive_accept_preview(tmp_path, monkeypatch, bound, {})
    assert _preview_blind(clean) == _fold_blind_lenses(bound, {}) == set()

    replayed, fold_kwargs, _calls, _ev = _drive_accept_preview(
        tmp_path, monkeypatch, bound, digests
    )
    assert fold_kwargs["other_candidate_digests"] == digests
    assert _preview_blind(replayed) == {qe.LENS_CORRECTNESS}
    assert _preview_blind(replayed) == _fold_blind_lenses(bound, digests)
