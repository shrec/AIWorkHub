"""A corrected resubmission after a rejected overbuild finding seals (NF-2026-02920).

The reviewer's first submit cited unchanged context lines and was refused with
``review_finding_0_overbuild_changed_source_required``; the corrected submit
that cites only changed lines must seal with the finding present, and a
correction that still fails must be refused naming the field, never as
``quality_review_empty_after_rejected_intent``.
"""

from __future__ import annotations

import importlib.util
from pathlib import Path

_BINDING = Path(__file__).with_name("test_reviewer_overbuild_binding_nf01867.py")
_SPEC = importlib.util.spec_from_file_location("_nf01867_helpers", _BINDING)
assert _SPEC is not None and _SPEC.loader is not None
helpers = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(helpers)

from aiworkhub import worker_ai_tools_mcp as worker_tools  # noqa: E402

PATH = helpers.PATH


def _finding(citation: str, surface: str) -> dict:
    return {
        **helpers._overbuild(surface),
        "evidence": f"Source Graph and diff show {citation}",
    }


def _sealed_findings(ctx) -> list[dict]:
    payloads = worker_tools.verify_audit_ledger(
        ctx.audit_ledger_path,
        ctx.audit_hmac_key_path,
        task_id=ctx.task_id,
        runner=ctx.runner,
        topic=ctx.topic,
        request_id=ctx.request_id,
    )["verified_payloads"]
    return [row for payload in payloads for row in payload["report"]["findings"]]


def test_citation_narrowed_to_changed_lines_after_rejection_seals(tmp_path):
    packet = helpers._packet()
    ctx = helpers._ctx(tmp_path, packet)

    first = helpers._submit(
        ctx, packet, [_finding(f"{PATH}:12-20", f"{PATH}:12-14")]
    )
    assert first["ok"] is False
    assert first["reason"].startswith("review_finding_0_overbuild_changed_source_required")
    assert first["terminal"] is False

    second = helpers._submit(
        ctx, packet, [_finding(f"{PATH}:12-14", f"{PATH}:12-14")]
    )
    assert second["ok"] is True, second
    assert second["finding_count"] == 1
    assert "dropped_unbound_overbuild" not in second
    sealed = _sealed_findings(ctx)
    assert len(sealed) == 1
    assert sealed[0]["category"] == "excess_scope"


def test_correction_that_still_fails_names_the_field_not_an_empty_report(tmp_path):
    packet = helpers._packet()
    ctx = helpers._ctx(tmp_path, packet)

    first = helpers._submit(
        ctx, packet, [_finding(f"{PATH}:12-20", f"{PATH}:12-14")]
    )
    assert first["reason"].startswith("review_finding_0_overbuild_changed_source_required")

    # The citation is fixed, but the removable surface is still not a changed line.
    second = helpers._submit(
        ctx, packet, [_finding(f"{PATH}:12-14", "ConfigWrapper")]
    )
    assert second["ok"] is False, second
    assert second["reason"].startswith(
        "review_finding_0_overbuild_removable_surface_unbound"
    )
    assert "quality_review_empty_after_rejected_intent" not in second["reason"]
    assert _sealed_findings(ctx) == []
