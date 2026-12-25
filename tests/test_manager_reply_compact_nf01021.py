"""NF-2026-01021: review_packet and accept_review answer compact by default.

``detail="summary"`` (the default) folds only green or advisory evidence and
names every folded section under ``folded_sections`` as ``{bytes, sha256}``;
``detail="full"`` returns the pre-change reply byte for byte. Fixtures are built
through the real ``completion_inbox.review_packet`` from card shapes modelled
on persisted review_ready cards (validation rows with pytest tails, gate
checks, destructive-diff rows, reviewer reports, base_ci, steering).

Approximate full vs summary bytes (json.dumps sort_keys) on these fixtures:
  review packet, all green:                      15,900 -> 5,900 (37%)
  review packet, failed row + undisposed finding: 18,700 -> 9,000 (48%)
  accept receipt (realistic, include_card none):   4,818 -> 2,215 (46%)
The failed fixture is the tight one: its red validation tail, the finding and
its prefilled dispose call are kept whole, as they must be.
"""

from __future__ import annotations

import contextlib
import copy
import hashlib
import json
import re
import sys
from pathlib import Path
from typing import Any

import pytest

SRC = Path(__file__).resolve().parents[1] / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from aiworkhub import completion_inbox, core, manager_reply_compact, server  # noqa: E402

PHASE_KEY = "accept_phase_seconds"


def _size(value: Any) -> int:
    return len(json.dumps(value, sort_keys=True).encode("utf-8"))


def _canonical_sha(value: Any) -> str:
    return hashlib.sha256(manager_reply_compact.canonical_bytes(value)).hexdigest()


# ---------------------------------------------------------------------------
# Fixtures modelled on persisted review_ready cards
# ---------------------------------------------------------------------------


def _pytest_tail(test_file: str, count: int, *, failed: str = "") -> str:
    lines = [f"{test_file}::test_case_{i:02d}_behaves PASSED" for i in range(count)]
    if failed:
        lines += [
            "=================================== FAILURES ===================================",
            f"___________________________ {failed} ___________________________",
            "    def test_reply_is_bounded():",
            ">       assert summary_bytes <= full_bytes // 2",
            "E       assert 9123 <= 6100",
            f"{test_file}:88: AssertionError",
            f"FAILED {test_file}::{failed} - assert 9123 <= 6100",
            f"1 failed, {count} passed in 4.21s",
        ]
    else:
        lines.append(f"{count} passed in 3.87s")
    return "\n".join(lines)[-1900:]


def _validation_rows(*, red: bool) -> list[dict[str, Any]]:
    rows = []
    for index, test_file in enumerate(
        ("tests/test_alpha_nf.py", "tests/test_beta_nf.py", "tests/test_gamma_nf.py")
    ):
        failing = red and index == 1
        rows.append({
            "declared_command": f"python -m pytest -q {test_file}",
            "executed_command": f".venv/bin/python -m pytest -q {test_file} -n 0",
            "returncode": 1 if failing else 0,
            "behavioral_role": "declared",
            "duration_seconds": 4.2,
            "stdout_tail": _pytest_tail(
                test_file, 36, failed="test_reply_is_bounded" if failing else ""
            ),
            "stderr_tail": "",
            "pytest_outcomes": {"passed": 36, "failed": 1} if failing else {"passed": 36},
            **(
                {"pytest_first_failure": f"{test_file}::test_reply_is_bounded assert 9123 <= 6100"}
                if failing
                else {}
            ),
        })
    return rows


def _gate_checks(*, red: bool) -> list[dict[str, Any]]:
    checks = [
        {"check_id": f"quality.{name}", "kind": kind, "status": "passed",
         "command": f"aiworkhub gate {name}", "summary": f"{name} clean on 6 changed paths"}
        for name, kind in (
            ("ruff", "lint"), ("mypy", "types"), ("scope", "scope"),
            ("required_outputs", "outputs"), ("single_definition", "rules"),
            ("fail_closed_default", "rules"), ("cache_discipline", "rules"),
            ("subprocess_lifecycle", "rules"), ("worker_mcp_receipts", "receipts"),
            ("module_ceiling", "size"), ("docstring_args", "docs"), ("secrets", "security"),
        )
    ]
    if red:
        checks.append({"check_id": "quality.module_budget", "kind": "size", "status": "failed",
                       "command": "aiworkhub gate module_budget",
                       "summary": "server.py grew past its line budget"})
    return checks


def _card(task_id: str, request_id: str, *, red: bool) -> dict[str, Any]:
    changed = [f"src/aiworkhub/mod_{i}.py" for i in range(5)] + ["tests/test_alpha_nf.py"]
    return {
        "task_id": task_id,
        "runner": "claude_opus-5",
        "topic": "needfix_conversion",
        "status": "review",
        "allowed_writes": changed,
        "terminal_review": {
            "substatus": "review_ready",
            "evidence": {
                "request_identity": {"request_id": request_id, "task_id": task_id},
                "changed_paths": changed,
                "changed_path_hashes": {path: "ab" * 32 for path in changed},
                "validation": _validation_rows(red=red),
                "quality_gate": {
                    "passed": not red,
                    "blocking_checks": ["quality.module_budget"] if red else [],
                    "review_risk_profile": {
                        "effective_tier": "medium",
                        "required_reviewer_lenses": ["correctness"],
                        "signals": ["mcp_surface", "manager_reply"],
                    },
                    "checks": _gate_checks(red=red),
                    "review_ready_destructive_diff_checks": [
                        {"check_id": f"destructive.{name}", "status": "passed",
                         "summary": f"no {name} in the candidate diff"}
                        for name in ("deleted_tests", "deleted_files", "weakened_asserts")
                    ],
                    "review_ready_citation_drift": [
                        {"doc": "docs/manager.md", "doc_line": 40,
                         "citation": "src/aiworkhub/server.py:8001",
                         "replacement": "src/aiworkhub/server.py:8020", "status": "moved"},
                    ],
                    "quality_verdict": {},
                },
            },
        },
    }


def _reports(*, red: bool) -> list[dict[str, Any]]:
    findings = [
        {"id": "O-1", "severity": "low", "disposition": "observation",
         "category": "excess_scope", "summary": "helper could live in the owner module",
         "evidence": "src/aiworkhub/mod_2.py:80"},
    ]
    if red:
        findings.insert(0, {
            "id": "F-1", "severity": "high", "disposition": "defect", "category": "general",
            "summary": "summary view drops the failed validation tail",
            "evidence": "src/aiworkhub/mod_0.py:42 fold loop ignores returncode",
        })
    return [{"lens": "correctness", "reviewer_request_id": "RV-1", "findings": findings}]


def _preview(*, red: bool) -> dict[str, Any]:
    return {
        "evaluated": True,
        "blocked": red,
        "blockers": (
            [{"kind": "refinement_required",
              "error": "refinement_required:reviewer:correctness:F-1"}]
            if red
            else []
        ),
        "reviewer_request_ids": ["RV-1"],
        "reviewer_request_id_source": "bound_children",
        "per_lens": [{"lens": "correctness", "task_id": "TR-1", "request_id": "RV-1",
                      "state": "review_ready", "usable": True, "required": True,
                      "selected": True}],
    }


def _green_base_ci(*_a: Any, **_k: Any) -> dict[str, Any]:
    return {
        "schema_id": "aiworkhub.ci_status.v1", "state": "ok", "available": True,
        "reason": "", "sha": "c" * 40,
        "runs": [
            {"workflow": name, "status": "completed", "conclusion": "success",
             "url": f"https://ci.example.invalid/run/{index}", "age_seconds": 600}
            for index, name in enumerate(("tests", "lint", "package"))
        ],
        "warnings": [],
    }


def _acked_steering(request_id: str) -> dict[str, Any]:
    return {
        "schema_id": "aiworkhub.worker_steering.review_section.v1",
        "request_id": request_id,
        "state": "present",
        "corrections": [
            {"seq": seq, "issued_at": "2026-12-12T10:0%d:00Z" % seq, "manager": "mgr",
             "message": "Keep the decision section whole; fold only green evidence. " * 3,
             "message_sha256": "d" * 64, "delivered": True,
             "delivered_at": "2026-12-12T10:0%d:05Z" % seq, "acked": True,
             "acked_at": "2026-12-12T10:0%d:09Z" % seq}
            for seq in (1, 2)
        ],
        "steering_unacknowledged": [],
        "undelivered": [],
    }


def _diff_context(findings: list[Any], _worktree: Any) -> dict[str, Any]:
    hunk = "\n".join(f"+    line {i}: folded = fold_stub(section)" for i in range(14))
    return {"items": [
        {"finding_id": f"reviewer:correctness:{row.get('id', 'O-1')}" if isinstance(row, dict)
         else "reviewer:correctness:O-1",
         "path": "src/aiworkhub/mod_0.py", "line": 42, "hunk": hunk}
        for row in (findings or [{"id": "O-1"}])
    ] * 2}


@pytest.fixture
def advisory(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(completion_inbox.ci_status, "base_ci_section", _green_base_ci)
    monkeypatch.setattr(completion_inbox, "_packet_steering_section", _acked_steering)
    monkeypatch.setattr(
        completion_inbox.task_store, "_request_worktree_path", lambda *_a, **_k: Path(".")
    )
    monkeypatch.setattr(
        completion_inbox.review_finding_context, "build_section", _diff_context
    )


def _packet(*, red: bool) -> dict[str, Any]:
    return completion_inbox.review_packet(
        "R-1", card=_card("T-1", "R-1", red=red), task_id="T-1",
        accept_preview=_preview(red=red), reviewer_reports=_reports(red=red),
    )


# ---------------------------------------------------------------------------
# compact_review_packet
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("red", [False, True], ids=["all_green", "failed_row_and_finding"])
def test_summary_packet_is_at_most_half_of_full(advisory: None, red: bool) -> None:
    full = _packet(red=red)
    assert full["ok"] is True
    summary = manager_reply_compact.compact_review_packet(full)
    full_bytes, summary_bytes = _size(full), _size(summary)
    print(f"review_packet fixture={'red' if red else 'green'} full={full_bytes} "
          f"summary={summary_bytes}")
    assert summary_bytes * 2 <= full_bytes, (full_bytes, summary_bytes)


@pytest.mark.parametrize("red", [False, True], ids=["all_green", "failed_row_and_finding"])
def test_no_decision_fact_is_lost(advisory: None, red: bool) -> None:
    full = _packet(red=red)
    summary = manager_reply_compact.compact_review_packet(full)

    def same(value_a: Any, value_b: Any) -> bool:
        return json.dumps(value_a, sort_keys=True) == json.dumps(value_b, sort_keys=True)

    for key in ("decision", "review", "diff", "accept_preview", "risk", "identity", "status"):
        assert same(summary[key], full[key]), key
    for key in ("destructive_diff_checks", "citation_drift", "quality_gate_blockers"):
        assert same(summary["gates"][key], full["gates"][key]), key
    assert summary["review"]["findings"] == full["review"]["findings"]
    if red:
        assert any(f["id"] == "F-1" for f in summary["review"]["findings"])
        assert summary["decision"]["dispose_calls"]
    failed_full = [row for row in full["gates"]["validation"] if row["returncode"] != 0]
    failed_summary = [row for row in summary["gates"]["validation"] if row["returncode"] != 0]
    assert same(failed_summary, failed_full)
    assert len(failed_full) == (1 if red else 0)
    if red:
        assert "FAILED" in failed_summary[0]["stdout_tail"]
    non_passed_full = [r for r in full["gates"]["quality_gate_checks"] if r["status"] != "passed"]
    assert same(summary["gates"]["quality_gate_checks"], non_passed_full)
    # Every validation row keeps its command and returncode.
    for row_full, row_summary in zip(full["gates"]["validation"], summary["gates"]["validation"]):
        assert row_summary["declared_command"] == row_full["declared_command"]
        assert row_summary["returncode"] == row_full["returncode"]


def test_folded_sections_are_named_with_their_digest(advisory: None) -> None:
    full = _packet(red=False)
    summary = manager_reply_compact.compact_review_packet(full)
    folded = summary["folded_sections"]
    assert summary["detail"] == "summary"
    assert 'detail="full"' in summary["folded_detail_hint"]
    for name in ("finding_diff_context", "base_ci", "steering"):
        assert name not in summary
        assert folded[name]["sha256"] == _canonical_sha(full[name])
        assert folded[name]["bytes"] == len(manager_reply_compact.canonical_bytes(full[name]))
    for index, row in enumerate(full["gates"]["validation"]):
        entry = folded[f"gates.validation[{index}].output_tails"]
        tails = {k: row[k] for k in ("stdout_tail", "stderr_tail") if row[k]}
        assert entry["sha256"] == _canonical_sha(tails)
        assert summary["gates"]["validation"][index]["output_tails_folded"] is True
    passed = [r for r in full["gates"]["quality_gate_checks"] if r["status"] == "passed"]
    entry = folded["gates.quality_gate_checks.passed"]
    assert entry["sha256"] == _canonical_sha(passed) and entry["rows"] == len(passed)


def test_compactors_never_mutate_their_input(advisory: None) -> None:
    packet = _packet(red=True)
    before = copy.deepcopy(packet)
    manager_reply_compact.compact_review_packet(packet)
    assert packet == before
    receipt = _receipt()
    before_receipt = copy.deepcopy(receipt)
    manager_reply_compact.compact_accept_receipt(receipt)
    assert receipt == before_receipt


def test_an_unknown_section_is_kept_verbatim(advisory: None) -> None:
    packet = _packet(red=False)
    packet["novel_section"] = {"rows": ["x" * 400], "status": "passed"}
    packet["gates"]["novel_gate_rows"] = [{"status": "passed", "summary": "y" * 300}]
    summary = manager_reply_compact.compact_review_packet(packet)
    assert summary["novel_section"] == packet["novel_section"]
    assert summary["gates"]["novel_gate_rows"] == packet["gates"]["novel_gate_rows"]


def test_red_or_unknown_advisory_sections_are_kept(advisory: None) -> None:
    packet = _packet(red=False)
    red_ci = _green_base_ci()
    red_ci["runs"][0]["conclusion"] = "failure"
    for base_ci in (red_ci, {"state": "unavailable", "reason": "gh_timeout", "warnings": []},
                    {**_green_base_ci(), "warnings": [{"kind": "base_ci_stuck"}]}):
        candidate = {**packet, "base_ci": base_ci}
        assert manager_reply_compact.compact_review_packet(candidate)["base_ci"] == base_ci
    unacked = _acked_steering("R-1")
    unacked["corrections"][1]["acked"] = False
    unacked["steering_unacknowledged"] = [2]
    for steering in (unacked, {"state": "unavailable", "reason": "OSError"}):
        candidate = {**packet, "steering": steering}
        assert manager_reply_compact.compact_review_packet(candidate)["steering"] == steering
    # A validation row with no integer returncode is never treated as green.
    candidate = copy.deepcopy(packet)
    candidate["gates"]["validation"][0]["returncode"] = None
    compacted = manager_reply_compact.compact_review_packet(candidate)
    assert compacted["gates"]["validation"][0] == candidate["gates"]["validation"][0]


def test_refusals_and_errors_are_returned_unchanged() -> None:
    for reply in ({"ok": False, "error": "card_unreadable"}, {"error": "x"},
                  {"ok": "true", "gates": {}}, ["not", "a", "dict"], None):
        assert manager_reply_compact.compact_review_packet(reply) is reply
        assert manager_reply_compact.compact_accept_receipt(reply) is reply


# ---------------------------------------------------------------------------
# aiworkhub_review_packet at the MCP layer
# ---------------------------------------------------------------------------

_TASK_FOR = {"R-A": "T-A", "R-B": "T-B"}


class _Manager:
    def status(self, request_id: str) -> dict[str, Any]:
        task_id = _TASK_FOR.get(request_id)
        if task_id is None:
            return {"ok": False, "error": "unknown_request"}
        return {"ok": True, "task_id": task_id}

    def accept_preview(self, request_id: str, task_id: str) -> dict[str, Any]:
        return _preview(red=request_id == "R-B")


def _fake_show(task_id: str) -> Any:
    request_id = {v: k for k, v in _TASK_FOR.items()}.get(task_id, "R-?")
    return core.TaskCtlResult(
        command=["show", task_id], returncode=0,
        stdout=json.dumps(_card(task_id, request_id, red=request_id == "R-B")), stderr="",
    )


@pytest.fixture
def tool(monkeypatch: pytest.MonkeyPatch, advisory: None) -> None:
    monkeypatch.setattr(server.process_launcher, "default_manager", lambda: _Manager())
    monkeypatch.setattr(server.core, "show_task", _fake_show)


def _dumps(value: Any) -> str:
    return json.dumps(value, sort_keys=True)


def test_full_detail_is_the_pre_change_reply(tool: None) -> None:
    for rid in ("R-A", "R-B"):
        resolved, source, refusal = server._request_id_for_tool(
            rid, "", prefer="review", tool="aiworkhub_review_packet"
        )
        assert refusal is None
        before = server._with_request_id_source(
            server._review_packet_one(resolved, "", 90_000), resolved, source
        )
        assert _dumps(server.aiworkhub_review_packet(rid, detail="full")) == _dumps(before)
    batch_before = server._review_packet_batch(["R-A", "R-B"], 40_000)
    batch_full = server.aiworkhub_review_packet(
        request_ids=["R-A", "R-B"], max_bytes=40_000, detail="full"
    )
    assert _dumps(batch_full) == _dumps(batch_before)


def test_summary_is_the_default_and_batch_members_match_single_calls(tool: None) -> None:
    for rid in ("R-A", "R-B"):
        default = server.aiworkhub_review_packet(rid)
        full = server.aiworkhub_review_packet(rid, detail="full")
        assert default == manager_reply_compact.compact_review_packet(full)
        assert default["detail"] == "summary"
    batch = server.aiworkhub_review_packet(request_ids=["R-A", "R-B"], max_bytes=40_000)
    assert batch["ok"] is True and "detail" not in batch
    for rid, packet in zip(["R-A", "R-B"], batch["packets"]):
        assert packet == server.aiworkhub_review_packet(rid, max_bytes=20_000)


def test_invalid_detail_is_refused_before_any_work(monkeypatch: pytest.MonkeyPatch) -> None:
    def boom() -> Any:
        raise AssertionError("no work may run for an invalid detail")

    monkeypatch.setattr(server.process_launcher, "default_manager", boom)
    for kwargs in ({"request_id": "R-A"}, {"request_ids": ["R-A"]}, {"view": "checklist"}):
        reply = server.aiworkhub_review_packet(detail="evidence", **kwargs)
        assert reply["ok"] is False and reply["error"] == "invalid_detail"
        assert reply["allowed"] == ["summary", "full"]


def test_refusals_are_identical_under_both_details(tool: None) -> None:
    calls = (
        {}, {"request_ids": []}, {"request_ids": [f"R-{i}" for i in range(9)]},
        {"request_id": "R-A", "request_ids": ["R-B"]}, {"view": "bogus"},
        {"task_ids": ["T-1"]},
    )
    for kwargs in calls:
        summary = server.aiworkhub_review_packet(**kwargs)
        assert summary["ok"] is False
        assert _dumps(summary) == _dumps(server.aiworkhub_review_packet(detail="full", **kwargs))
    batch = server.aiworkhub_review_packet(request_ids=["R-A", "R-NOPE"])
    batch_full = server.aiworkhub_review_packet(request_ids=["R-A", "R-NOPE"], detail="full")
    assert _dumps(batch["packets"][1]) == _dumps(batch_full["packets"][1])


def test_checklist_view_is_unchanged(monkeypatch: pytest.MonkeyPatch) -> None:
    sentinel = {"ok": True, "schema_id": "checklist", "codex_review_checklist": ["x" * 50]}
    monkeypatch.setattr(server, "_review_checklist_reply", lambda *_a: sentinel)
    assert server.aiworkhub_review_packet(view="checklist") is sentinel
    assert server.aiworkhub_review_packet(view="checklist", detail="full") is sentinel


def test_a_compactor_exception_returns_the_full_reply(
    tool: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    full = server.aiworkhub_review_packet("R-A", detail="full")

    def broken(_packet: Any) -> Any:
        raise ValueError("compactor bug")

    monkeypatch.setattr(manager_reply_compact, "compact_review_packet", broken)
    reply = server.aiworkhub_review_packet("R-A")
    assert reply == {**full, "compact_error": "ValueError"}
    batch = server.aiworkhub_review_packet(request_ids=["R-A"])
    assert batch["packets"][0]["compact_error"] == "ValueError"


# ---------------------------------------------------------------------------
# aiworkhub_agent_accept_review
# ---------------------------------------------------------------------------


def _accept_result() -> dict[str, Any]:
    promoted = [f"src/aiworkhub/mod_{i}.py" for i in range(5)] + ["tests/test_alpha_nf.py"]
    return {
        "ok": True,
        "request_id": "R-1",
        "task_id": "T-1",
        "promoted_paths": promoted,
        "reviewer_finalization": [
            {"task_id": f"TR-{lens}", "finished": True, "cleanup_error": ""}
            for lens in ("correctness", "security", "maintainability")
        ],
        "acceptance_evidence_record": {
            "schema_id": "aiworkhub.evidence_record.v1",
            "evidence_level": "L3_REVALIDATED",
            "severity": "NONE",
            "confidence": "HIGH",
            "reference": {
                "kind": "attempt_artifact_manifest",
                "path": ".aiworkhub/runtime/process_logs/attempt-artifacts/R-1/manifest.json",
                "sha256": "e" * 64,
                "request_id": "R-1",
            },
            "verified_by": "aiworkhub_agent_accept_review",
            "message": (
                "Accepted after scope, required-output and declared validation gates re-ran "
                "against the retained isolated worktree; every changed path hash matched the "
                "review_ready baseline and the combined canonical+candidate tree passed. "
            ) * 3,
        },
        "accepted_outcome_receipt": {
            "schema_id": "aiworkhub.accepted_outcome_receipt.v1",
            "receipt_id": "AOR-R-1",
            "request_id": "R-1",
            "task_id": "T-1",
            "outcome": "accepted",
            "candidate_tree_sha256": "f" * 64,
            "accepted_path_hashes": {path: "a" * 64 for path in promoted},
            "validation": [
                {"command": f"python -m pytest -q tests/test_{name}.py", "returncode": 0,
                 "duration_seconds": 41.2, "stdout_sha256": "b" * 64}
                for name in ("alpha_nf", "beta_nf", "gamma_nf", "delta_nf")
            ],
            "reviewer_receipts": [
                {"reviewer_request_id": f"RV-{lens}", "lens": lens, "verdict": "pass",
                 "receipt_sha256": "c" * 64}
                for lens in ("correctness", "security", "maintainability")
            ],
            "quality_gate_sha256": "d" * 64,
            "recorded_at": "2026-12-12T10:00:00Z",
        },
        "needfix_closure": {"closed": ["NF-2026-01021"], "skipped": []},
        "learning_commit_owed": {
            "schema_id": "aiworkhub.learning_commit_owed.v1", "owed": True,
            "request_id": "R-1", "task_id": "T-1", "outcome": "accepted",
            "tool": "aiworkhub_manager_learning_commit",
        },
        "allowed_writes_amendment": ["tests/test_beta_nf.py"],
        "warnings": ["workspace_cleanup_skipped"],
    }


def _receipt() -> dict[str, Any]:
    return {
        "schema_id": "aiworkhub.accept_review_receipt.v1",
        **_accept_result(),
        "status": "done",
        "worker_status": "accepted",
        "card_sha256": "9" * 64,
        "card_bytes": 4096,
        "include_card": "none",
        "commit": {"state": "committed", "sha": "1" * 40, "paths": ["src/aiworkhub/mod_0.py"],
                   "message_subject": "fix(needfix_conversion): lean replies"},
        PHASE_KEY: {"snapshot_before_accept": 0.01, "accept_review": 12.5,
                    "commit_promoted": 0.4},
        "learning_disposition": {"ok": True, "disposition": "no_new_lesson"},
    }


_KEPT_RECEIPT_KEYS = (
    "ok", "schema_id", "status", "worker_status", "card_sha256", "card_bytes",
    "promoted_paths", "commit", "needfix_closure", "learning_commit_owed",
    "learning_disposition", "allowed_writes_amendment", PHASE_KEY, "warnings",
    "include_card", "request_id", "task_id",
)


def test_summary_receipt_is_at_most_half_and_keeps_every_decision_key() -> None:
    full = _receipt()
    summary = manager_reply_compact.compact_accept_receipt(full)
    full_bytes, summary_bytes = _size(full), _size(summary)
    print(f"accept_receipt full={full_bytes} summary={summary_bytes}")
    assert summary_bytes * 2 <= full_bytes, (full_bytes, summary_bytes)
    for key in _KEPT_RECEIPT_KEYS:
        assert _dumps(summary[key]) == _dumps(full[key]), key
    for key in manager_reply_compact.RECEIPT_FOLD_KEYS:
        assert summary["folded_sections"][key]["sha256"] == _canonical_sha(full[key])
    assert summary["reviewer_finalization"] == [
        {"task_id": row["task_id"]} for row in full["reviewer_finalization"]
    ]
    assert summary["accepted_outcome_receipt"] == {
        "schema_id": "aiworkhub.accepted_outcome_receipt.v1", "receipt_id": "AOR-R-1",
        "request_id": "R-1", "task_id": "T-1", "candidate_tree_sha256": "f" * 64,
        "quality_gate_sha256": "d" * 64,
    }
    assert summary["acceptance_evidence_record"] == {
        "schema_id": "aiworkhub.evidence_record.v1"
    }


def test_a_folded_receipt_error_is_never_hidden() -> None:
    receipt = _receipt()
    receipt["reviewer_finalization"][1]["cleanup_error"] = "workspace busy"
    summary = manager_reply_compact.compact_accept_receipt(receipt)
    assert summary["reviewer_finalization"][1] == {
        "task_id": "TR-security", "cleanup_error": "workspace busy"
    }


def test_a_structured_receipt_error_is_kept_whole() -> None:
    receipt = _receipt()
    error = {"code": "workspace_busy", "detail": [{"pid": 7}]}
    receipt["reviewer_finalization"][1]["cleanup_error"] = error
    summary = manager_reply_compact.compact_accept_receipt(receipt)
    assert summary["reviewer_finalization"][1]["cleanup_error"] == error


def test_a_null_receipt_section_stays_null_and_is_not_folded() -> None:
    receipt = _receipt()
    receipt["acceptance_evidence_record"] = None
    summary = manager_reply_compact.compact_accept_receipt(receipt)
    assert summary["acceptance_evidence_record"] is None
    assert "acceptance_evidence_record" not in summary["folded_sections"]


def _daemon_status() -> dict[str, Any]:
    return {
        "ok": True, "triggered": True, "status": "running", "queued": 2, "job_id": "J-9",
        "reason": "refresh", "workers": [{"pid": n, "files": ["f" * 40] * 20} for n in range(40)],
        "index": {"files": 2275, "detail": "x" * 4000},
    }


def test_summary_folds_source_graph_refresh_to_its_scalar_keys() -> None:
    receipt = _receipt()
    status = _daemon_status()
    receipt["source_graph_refresh"] = status
    summary = manager_reply_compact.compact_accept_receipt(receipt)
    assert summary["source_graph_refresh"] == {
        "ok": True, "triggered": True, "status": "running", "queued": 2, "job_id": "J-9",
        "reason": "refresh",
    }
    assert summary["folded_sections"]["source_graph_refresh"] == {
        "bytes": len(manager_reply_compact.canonical_bytes(status)), "sha256": _canonical_sha(status),
    }
    assert receipt["source_graph_refresh"] == status  # the input is never mutated


def test_refresh_error_keys_survive_whatever_their_type_and_other_keys_must_be_scalar() -> None:
    receipt = _receipt()
    error = {"code": "daemon_down", "detail": [{"pid": 7}]}
    receipt["source_graph_refresh"] = {
        "ok": False, "error": error, "last_error": ["a", {"b": 1}], "status": {"nested": 1},
        "queued": None,
    }
    summary = manager_reply_compact.compact_accept_receipt(receipt)
    assert summary["source_graph_refresh"] == {
        "ok": False, "queued": None, "error": error, "last_error": ["a", {"b": 1}],
    }


def test_refresh_without_scalar_keys_folds_to_an_empty_object() -> None:
    receipt = _receipt()
    receipt["source_graph_refresh"] = {"daemon": {"pid": 1}, "files": [1, 2, 3]}
    summary = manager_reply_compact.compact_accept_receipt(receipt)
    assert summary["source_graph_refresh"] == {}
    assert "source_graph_refresh" in summary["folded_sections"]


@pytest.mark.parametrize("value", ["running", None, 7, [{"ok": True}]])
def test_a_non_dict_refresh_stays_verbatim_and_is_not_folded(value: Any) -> None:
    receipt = _receipt()
    receipt["source_graph_refresh"] = value
    summary = manager_reply_compact.compact_accept_receipt(receipt)
    assert summary["source_graph_refresh"] == value
    assert "source_graph_refresh" not in summary["folded_sections"]


def test_a_receipt_without_refresh_gains_no_refresh_key() -> None:
    summary = manager_reply_compact.compact_accept_receipt(_receipt())
    assert "source_graph_refresh" not in summary
    assert "source_graph_refresh" not in summary["folded_sections"]


def test_accept_tool_full_detail_keeps_the_whole_refresh_status(monkeypatch: pytest.MonkeyPatch) -> None:
    # The accept path stamps its own source_graph_refresh on the receipt; whatever
    # dict it is, detail=full carries it whole and the summary folds it.
    _patch_accept(monkeypatch, _accept_result())
    full = server.aiworkhub_agent_accept_review("R-1", "T-1", detail="full")
    refresh = full["source_graph_refresh"]
    assert isinstance(refresh, dict) and "folded_sections" not in full
    summary = server.aiworkhub_agent_accept_review("R-1", "T-1")
    assert set(summary["source_graph_refresh"]) <= {
        "ok", "triggered", "status", "queued", "job_id", "reason", "error", "last_error",
    }
    assert summary["source_graph_refresh"].items() <= refresh.items()
    assert summary["folded_sections"]["source_graph_refresh"] == manager_reply_compact.fold_stub(refresh)


class _AcceptManager:
    def __init__(self, result: dict[str, Any]) -> None:
        self.result = result
        self.calls: list[tuple[str, str]] = []

    def accept_review(self, request_id: str, task_id: str, **_kwargs: Any) -> dict[str, Any]:
        self.calls.append((request_id, task_id))
        return copy.deepcopy(self.result)


def _patch_accept(monkeypatch: pytest.MonkeyPatch, result: dict[str, Any]) -> _AcceptManager:
    manager = _AcceptManager(result)
    card = {"task_id": "T-1", "status": "done", "worker_status": "accepted", "title": "lean"}
    monkeypatch.setattr(server.process_launcher, "default_manager", lambda: manager)
    monkeypatch.setattr(server, "_accept_in_flight_refusal", lambda *_a: None)
    monkeypatch.setattr(server, "_TaskAcceptScope", lambda _task_id: contextlib.nullcontext())
    monkeypatch.setattr(server, "_with_runtime_generation", lambda receipt: receipt)
    monkeypatch.setattr(server.accept_commit, "snapshot_before_accept", lambda *_a, **_k: None)
    monkeypatch.setattr(
        server.accept_commit, "commit_promoted",
        lambda *_a, **_k: {"state": "skipped", "reason": "stubbed", "paths": []},
    )
    monkeypatch.setattr(server.task_store, "get_task", lambda *_a: dict(card))
    return manager


def _without_timings(reply: dict[str, Any]) -> dict[str, Any]:
    phases = reply.get(PHASE_KEY)
    if isinstance(phases, dict):
        return {**reply, PHASE_KEY: dict.fromkeys(sorted(phases), 0.0)}
    return reply


def test_accept_tool_summary_full_and_include_card(monkeypatch: pytest.MonkeyPatch) -> None:
    manager = _patch_accept(monkeypatch, _accept_result())
    full = server.aiworkhub_agent_accept_review("R-1", "T-1", detail="full")
    assert "folded_sections" not in full and "detail" not in full
    assert full["accepted_outcome_receipt"] == _accept_result()["accepted_outcome_receipt"]
    summary = server.aiworkhub_agent_accept_review("R-1", "T-1")
    assert _dumps(_without_timings(summary)) == _dumps(
        _without_timings(manager_reply_compact.compact_accept_receipt(full))
    )
    with_card = server.aiworkhub_agent_accept_review("R-1", "T-1", include_card="full")
    assert with_card["include_card"] == "full" and with_card["card"]
    full_card = server.aiworkhub_agent_accept_review(
        "R-1", "T-1", include_card="full", detail="full"
    )
    assert with_card["card"] == full_card["card"]
    assert len(manager.calls) == 4


def test_accept_invalid_detail_is_refused_before_the_accept(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    manager = _patch_accept(monkeypatch, _accept_result())

    def scope(_task_id: str) -> Any:
        raise AssertionError("the task lifecycle lock must not be taken")

    monkeypatch.setattr(server, "_TaskAcceptScope", scope)
    reply = server.aiworkhub_agent_accept_review("R-1", "T-1", detail="evidence")
    assert reply["ok"] is False and reply["error"] == "invalid_detail"
    assert manager.calls == []


def test_accept_refusals_are_identical_under_both_details(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    refused = {"ok": False, "error": "validation_failed", "request_id": "R-1",
               "promoted_paths": [], "reviewer_finalization": [{"task_id": "TR-1"}]}
    _patch_accept(monkeypatch, refused)
    summary = server.aiworkhub_agent_accept_review("R-1", "T-1")
    full = server.aiworkhub_agent_accept_review("R-1", "T-1", detail="full")
    assert summary["ok"] is False
    assert _dumps(_without_timings(summary)) == _dumps(_without_timings(full))
    monkeypatch.setattr(server, "_accept_in_flight_refusal",
                        lambda *_a: {"ok": False, "error": "accept_in_progress"})
    assert _dumps(server.aiworkhub_agent_accept_review("R-1", "T-1")) == _dumps(
        server.aiworkhub_agent_accept_review("R-1", "T-1", detail="full")
    )


def test_accept_compactor_exception_returns_the_full_receipt(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_accept(monkeypatch, _accept_result())

    def broken(_receipt: Any) -> Any:
        raise KeyError("compactor bug")

    monkeypatch.setattr(manager_reply_compact, "compact_accept_receipt", broken)
    reply = server.aiworkhub_agent_accept_review("R-1", "T-1")
    assert reply["ok"] is True and reply["compact_error"] == "KeyError"
    assert reply["accepted_outcome_receipt"] == _accept_result()["accepted_outcome_receipt"]


def test_detail_is_documented_once_per_tool_and_last_in_the_signature() -> None:
    import inspect

    for tool_fn in (server.aiworkhub_review_packet, server.aiworkhub_agent_accept_review):
        params = list(inspect.signature(tool_fn).parameters)
        assert params[-1] == "detail"
        assert inspect.signature(tool_fn).parameters["detail"].default == "summary"
        args_block = (inspect.getdoc(tool_fn) or "").split("Args:", 1)[1]
        assert len(re.findall(r"^\s+detail: ", args_block, flags=re.MULTILINE)) == 1
    assert server._REPLY_DETAIL_MODES == ("summary", "full")
