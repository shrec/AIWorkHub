"""Semantic-edit coverage: the measurement that answers "does everyone use it?".

The apply receipt alone proves a worker used the tool AT LEAST ONCE.  These
tests cover the join that gives it a denominator (the candidate's changed
paths), the three policy exceptions, the difference between "unmeasured" and
"zero coverage", the ratio arithmetic, and the boundary that matters most:
this record gates nothing.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from pathlib import Path
from types import SimpleNamespace

from aiworkhub import dashboard
from aiworkhub import dashboard_kpis
from aiworkhub import process_launcher
from aiworkhub import worker_ai_tools_mcp as worker_tools


REPO_ROOT = Path(__file__).resolve().parents[1]


def _digest(relative: str) -> str:
    return hashlib.sha256(relative.encode("utf-8")).hexdigest()


def _workspace(
    tmp_path: Path,
    files: dict[str, bytes],
    baseline: dict[str, str | None],
    *,
    inherited_rework_paths: tuple[str, ...] | None = None,
):
    root = tmp_path / "worktree"
    for relative, payload in files.items():
        target = root / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(payload)
    workspace = SimpleNamespace(
        path=root,
        workspace_baseline=dict(baseline),
        tree_baseline=None,
    )
    if inherited_rework_paths is not None:
        # Only set when asked: the default object keeps lacking the attribute,
        # exactly as before.
        workspace.inherited_rework_paths = tuple(inherited_rework_paths)
    return workspace


def _gate(receipts, *, ok: bool = True, declarations=None):
    verification = {"ok": ok, "semantic_edit_apply_receipts": list(receipts)}
    if declarations is not None:
        verification["semantic_edit_exception_declarations"] = list(declarations)
    return {"verification": verification}


def _receipt(relative: str, **overrides):
    row = {
        "path_sha256": _digest(relative),
        "file_bytes": 1000,
        "range_count": 1,
        "old_region_bytes": 40,
        "replacement_bytes": 50,
        "model_reemitted_old_bytes": 0,
        "token_savings_claimed": False,
    }
    row.update(overrides)
    return row


# ---------------------------------------------------------------------------
# The join: an apply receipt has to reach the path it edited.
# ---------------------------------------------------------------------------

def test_join_separates_applied_raw_only_and_new_file_paths(tmp_path: Path) -> None:
    workspace = _workspace(
        tmp_path,
        {
            "src/applied.py": b"a" * 300,
            "src/raw.py": b"b" * 100,
            "src/brand_new.py": b"c" * 700,
        },
        baseline={
            "src/applied.py": "old-hash",
            "src/raw.py": "old-hash",
            # No baseline hash: the path did not exist when the workspace was
            # created, so the policy's "a new file" exception applies.
            "src/brand_new.py": None,
        },
    )

    record = process_launcher._semantic_edit_coverage(
        ["src/applied.py", "src/raw.py", "src/brand_new.py"],
        workspace=workspace,
        worker_mcp_gate=_gate([_receipt("src/applied.py")]),
        granted_tool_names=("aiworkhub_worker_semantic_edit_apply",),
    )

    assert record["measured"] is True
    assert record["changed_paths_count"] == 3
    assert record["paths_new_file"] == 1
    assert record["eligible_paths_count"] == 2
    assert record["paths_with_apply"] == 1
    assert record["paths_raw_only"] == ["src/raw.py"]
    assert record["paths_raw_only_count"] == 1
    assert record["apply_receipts_joined"] == 1
    assert record["apply_receipts_unjoinable"] == 0
    # The new file never enters the denominator.
    assert record["bytes_changed"] == 400
    assert record["bytes_via_apply"] == 300


def test_receipt_for_a_path_the_attempt_did_not_change_is_unjoinable(
    tmp_path: Path,
) -> None:
    workspace = _workspace(
        tmp_path,
        {"src/a.py": b"x" * 10},
        baseline={"src/a.py": "old-hash"},
    )

    record = process_launcher._semantic_edit_coverage(
        ["src/a.py"],
        workspace=workspace,
        worker_mcp_gate=_gate([
            _receipt("src/a.py"),
            _receipt("src/reverted.py"),
        ]),
        granted_tool_names=("aiworkhub_worker_semantic_edit_apply",),
    )

    assert record["apply_receipts_total"] == 2
    assert record["apply_receipts_joined"] == 1
    assert record["apply_receipts_unjoinable"] == 1


def test_identifier_rule_is_shared_with_the_authenticated_ledger(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "worktree"
    target = repo / "src" / "module.py"
    target.parent.mkdir(parents=True)
    target.write_bytes(b"before\ndef target():\n    return 1\nafter\n")
    ledger = tmp_path / "audit.jsonl"
    key_path = tmp_path / "audit.key"
    key_path.write_bytes(b"k" * 32)
    ctx = worker_tools.WorkerToolContext(
        task_id="TASK",
        runner="runner",
        topic="topic",
        request_id="request",
        repo=repo,
        authority_repo=tmp_path,
        source_graph_targets=("src/module.py",),
        session_topic="topic",
        audit_ledger_path=ledger,
        audit_hmac_key_path=key_path,
        allowed_writes=("src/*.py",),
    )
    session = worker_tools.WorkerSemanticEditSession(ctx)
    prepared = session.prepare(file_path="src/module.py", start_line=2, end_line=3)
    assert session.apply(
        target_id=prepared["target_id"],
        new="def target():\n    return 2",
        idempotency_key="edit-1",
    )["ok"] is True

    verified = worker_tools.verify_audit_ledger(
        ledger, key_path,
        task_id="TASK", runner="runner", topic="topic", request_id="request",
    )
    receipt = verified["semantic_edit_apply_receipts"][0]

    assert receipt["path_sha256"] == process_launcher.semantic_edit_path_identifier(
        "src/module.py"
    )
    # The ledger still carries no path text at all.
    assert "src/module.py" not in json.dumps(verified, sort_keys=True)


# ---------------------------------------------------------------------------
# The three policy exceptions: derived where the runtime can derive them,
# declared where only the worker can know.
# ---------------------------------------------------------------------------

def test_new_file_is_derived_from_the_missing_baseline_hash(tmp_path: Path) -> None:
    workspace = _workspace(
        tmp_path, {"src/new.py": b"n" * 50}, baseline={"src/new.py": None},
    )

    record = process_launcher._semantic_edit_coverage(
        ["src/new.py"],
        workspace=workspace,
        worker_mcp_gate=_gate([]),
        granted_tool_names=("aiworkhub_worker_semantic_edit_apply",),
    )

    assert record["derived_exceptions"] == [{
        "path": "src/new.py",
        "exception": "new_file",
        "basis": "no_baseline_hash_at_workspace_creation",
        "source": "runtime_derivation",
    }]
    assert record["undeclared_raw_only"] == []
    assert record["paths_raw_only_count"] == 0
    # Nothing eligible was changed, so there is no ratio to state.
    assert record["coverage_ratio"] is None


def test_adapter_without_the_tool_is_derived_from_its_granted_tool_list(
    tmp_path: Path,
) -> None:
    workspace = _workspace(
        tmp_path, {"src/a.py": b"a" * 20}, baseline={"src/a.py": "old-hash"},
    )

    record = process_launcher._semantic_edit_coverage(
        ["src/a.py"],
        workspace=workspace,
        worker_mcp_gate=_gate([]),
        granted_tool_names=(
            "aiworkhub_worker_source_graph_query",
            "aiworkhub_worker_session_current_state",
        ),
    )

    assert record["adapter_semantic_edit_granted"] is False
    assert record["derived_exceptions"] == [{
        "path": "src/a.py",
        "exception": "adapter_without_tools",
        "basis": "semantic_edit_apply_absent_from_granted_tool_names",
        "source": "runtime_derivation",
    }]
    # Derived, so it is NOT an undeclared raw edit.
    assert record["undeclared_raw_only"] == []
    assert record["paths_raw_only_count"] == 1
    assert record["coverage_ratio"] == 0.0


def test_unknown_granted_tool_list_never_excuses_a_raw_edit(tmp_path: Path) -> None:
    workspace = _workspace(
        tmp_path, {"src/a.py": b"a" * 20}, baseline={"src/a.py": "old-hash"},
    )

    record = process_launcher._semantic_edit_coverage(
        ["src/a.py"],
        workspace=workspace,
        worker_mcp_gate=_gate([]),
        granted_tool_names=(),
    )

    assert record["adapter_semantic_edit_granted"] is None
    assert record["derived_exceptions"] == []
    assert record["undeclared_raw_only"] == ["src/a.py"]


def test_spans_most_of_a_file_is_declared_and_explicitly_uncorroborated(
    tmp_path: Path,
) -> None:
    workspace = _workspace(
        tmp_path, {"src/a.py": b"a" * 20}, baseline={"src/a.py": "old-hash"},
    )

    record = process_launcher._semantic_edit_coverage(
        ["src/a.py"],
        workspace=workspace,
        worker_mcp_gate=_gate(
            [],
            declarations=[{
                "path_sha256": _digest("src/a.py"),
                "exception": "spans_most_of_file",
                "reason": "rewrote the whole module body",
            }],
        ),
        granted_tool_names=("aiworkhub_worker_semantic_edit_apply",),
    )

    assert record["declared_exceptions"] == [{
        "path": "src/a.py",
        "exception": "spans_most_of_file",
        "reason": "rewrote the whole module body",
        "source": "worker_declaration",
        "corroborated": False,
        "corroboration": "no_byte_evidence_for_a_raw_write",
    }]
    assert record["undeclared_raw_only"] == []
    # A declaration is evidence, not an excuse: the path stays raw-only and
    # still counts against the byte ratio.
    assert record["paths_raw_only"] == ["src/a.py"]
    assert record["coverage_ratio"] == 0.0


def test_a_declaration_that_contradicts_the_baseline_is_not_corroborated(
    tmp_path: Path,
) -> None:
    workspace = _workspace(
        tmp_path, {"src/a.py": b"a" * 20}, baseline={"src/a.py": "old-hash"},
    )

    record = process_launcher._semantic_edit_coverage(
        ["src/a.py"],
        workspace=workspace,
        worker_mcp_gate=_gate(
            [],
            declarations=[{
                "path_sha256": _digest("src/a.py"),
                "exception": "new_file",
                "reason": "claimed new",
            }],
        ),
        granted_tool_names=("aiworkhub_worker_semantic_edit_apply",),
    )

    declared = record["declared_exceptions"][0]
    assert declared["corroborated"] is False
    assert declared["corroboration"] == "baseline_hash_present_for_path"


def test_an_unknown_exception_code_is_reported_not_accepted(tmp_path: Path) -> None:
    workspace = _workspace(
        tmp_path, {"src/a.py": b"a" * 20}, baseline={"src/a.py": "old-hash"},
    )

    record = process_launcher._semantic_edit_coverage(
        ["src/a.py"],
        workspace=workspace,
        worker_mcp_gate=_gate(
            [],
            declarations=[{
                "path_sha256": _digest("src/a.py"),
                "exception": "i_was_in_a_hurry",
                "reason": "",
            }],
        ),
        granted_tool_names=("aiworkhub_worker_semantic_edit_apply",),
    )

    declared = record["declared_exceptions"][0]
    assert declared["corroborated"] is False
    assert declared["corroboration"] == "unknown_exception_code"


def test_undeclared_raw_edit_is_the_signal_this_record_exists_for(
    tmp_path: Path,
) -> None:
    workspace = _workspace(
        tmp_path,
        {"src/a.py": b"a" * 20, "src/b.py": b"b" * 20},
        baseline={"src/a.py": "old-hash", "src/b.py": "old-hash"},
    )

    record = process_launcher._semantic_edit_coverage(
        ["src/a.py", "src/b.py"],
        workspace=workspace,
        worker_mcp_gate=_gate([_receipt("src/a.py")]),
        granted_tool_names=("aiworkhub_worker_semantic_edit_apply",),
    )

    assert record["undeclared_raw_only"] == ["src/b.py"]
    assert record["undeclared_raw_only_count"] == 1


# ---------------------------------------------------------------------------
# Absence of evidence is never zero.
# ---------------------------------------------------------------------------

def test_unverified_ledger_is_unmeasured_not_zero_coverage(tmp_path: Path) -> None:
    workspace = _workspace(
        tmp_path, {"src/a.py": b"a" * 20}, baseline={"src/a.py": "old-hash"},
    )

    record = process_launcher._semantic_edit_coverage(
        ["src/a.py"],
        workspace=workspace,
        worker_mcp_gate=_gate([], ok=False),
        granted_tool_names=("aiworkhub_worker_semantic_edit_apply",),
    )

    assert record["measured"] is False
    assert record["unmeasured_reason"] == "ledger_unverified"
    assert record["coverage_ratio"] is None
    assert record["paths_raw_only"] == []


def test_absent_gate_is_unmeasured_not_zero_coverage(tmp_path: Path) -> None:
    workspace = _workspace(
        tmp_path, {"src/a.py": b"a" * 20}, baseline={"src/a.py": "old-hash"},
    )

    record = process_launcher._semantic_edit_coverage(
        ["src/a.py"], workspace=workspace, worker_mcp_gate=None,
    )

    assert record["measured"] is False
    assert record["unmeasured_reason"] == "ledger_unverified"
    assert record["coverage_ratio"] is None


def test_an_attempt_that_changed_nothing_is_unmeasured(tmp_path: Path) -> None:
    record = process_launcher._semantic_edit_coverage(
        [],
        workspace=_workspace(tmp_path, {}, baseline={}),
        worker_mcp_gate=_gate([]),
    )

    assert record["measured"] is False
    assert record["unmeasured_reason"] == "no_changed_paths"
    assert record["coverage_ratio"] is None


def test_receipts_written_before_the_identifier_existed_are_unmeasurable(
    tmp_path: Path,
) -> None:
    workspace = _workspace(
        tmp_path, {"src/a.py": b"a" * 20}, baseline={"src/a.py": "old-hash"},
    )
    legacy = _receipt("src/a.py")
    legacy.pop("path_sha256")

    record = process_launcher._semantic_edit_coverage(
        ["src/a.py"],
        workspace=workspace,
        worker_mcp_gate=_gate([legacy]),
        granted_tool_names=("aiworkhub_worker_semantic_edit_apply",),
    )

    assert record["measured"] is False
    assert record["unmeasured_reason"] == "receipts_without_path_identifier"
    assert record["apply_receipts_total"] == 1
    assert record["coverage_ratio"] is None


def test_a_verified_ledger_with_no_applies_is_a_real_zero_not_unmeasured(
    tmp_path: Path,
) -> None:
    workspace = _workspace(
        tmp_path, {"src/a.py": b"a" * 20}, baseline={"src/a.py": "old-hash"},
    )

    record = process_launcher._semantic_edit_coverage(
        ["src/a.py"],
        workspace=workspace,
        worker_mcp_gate=_gate([]),
        granted_tool_names=("aiworkhub_worker_semantic_edit_apply",),
    )

    assert record["measured"] is True
    assert record["unmeasured_reason"] == ""
    assert record["coverage_ratio"] == 0.0
    assert record["paths_raw_only"] == ["src/a.py"]


def test_bridge_observed_applies_outside_the_ledger_are_unmeasured_not_zero(
    tmp_path: Path,
) -> None:
    """The vscode_lm route reports edits on its own stream, not the ledger."""

    workspace = _workspace(
        tmp_path, {"src/a.py": b"a" * 20}, baseline={"src/a.py": "old-hash"},
    )

    record = process_launcher._semantic_edit_coverage(
        ["src/a.py"],
        workspace=workspace,
        worker_mcp_gate=_gate([]),
        granted_tool_names=("aiworkhub_worker_semantic_edit_apply",),
        runtime_evidence={
            "schema_id": "aiworkhub.semantic_edit_runtime_evidence.v1",
            "observed": True,
            "file_count": 1,
        },
    )

    assert record["measured"] is False
    assert record["unmeasured_reason"] == (
        "applies_observed_outside_the_authenticated_ledger"
    )
    assert record["coverage_ratio"] is None


def test_a_deleted_path_leaves_the_denominator_rather_than_scoring_zero(
    tmp_path: Path,
) -> None:
    workspace = _workspace(
        tmp_path, {"src/kept.py": b"k" * 40}, baseline={
            "src/kept.py": "old-hash", "src/gone.py": "old-hash",
        },
    )

    record = process_launcher._semantic_edit_coverage(
        ["src/kept.py", "src/gone.py"],
        workspace=workspace,
        worker_mcp_gate=_gate([_receipt("src/kept.py")]),
        granted_tool_names=("aiworkhub_worker_semantic_edit_apply",),
    )

    assert record["paths_deleted"] == 1
    assert record["eligible_paths_count"] == 1
    assert record["coverage_ratio"] == 1.0


# ---------------------------------------------------------------------------
# Ratio arithmetic, and the byte label that stays a byte label.
# ---------------------------------------------------------------------------

def test_coverage_ratio_is_a_byte_weighted_share_of_changed_files(
    tmp_path: Path,
) -> None:
    workspace = _workspace(
        tmp_path,
        {"src/big.py": b"b" * 750, "src/small.py": b"s" * 250},
        baseline={"src/big.py": "old-hash", "src/small.py": "old-hash"},
    )

    record = process_launcher._semantic_edit_coverage(
        ["src/big.py", "src/small.py"],
        workspace=workspace,
        worker_mcp_gate=_gate([_receipt("src/big.py")]),
        granted_tool_names=("aiworkhub_worker_semantic_edit_apply",),
    )

    assert record["bytes_changed"] == 1000
    assert record["bytes_via_apply"] == 750
    assert record["coverage_ratio"] == 0.75
    assert record["bytes_basis"] == "changed_file_size_at_finalization"
    # Bytes are bytes. Never tokens, never money.
    assert record["token_savings_claimed"] is False
    assert record["measurement_only"] is True


def test_full_coverage_is_exactly_one(tmp_path: Path) -> None:
    workspace = _workspace(
        tmp_path,
        {"src/a.py": b"a" * 11, "src/b.py": b"b" * 13},
        baseline={"src/a.py": "old-hash", "src/b.py": "old-hash"},
    )

    record = process_launcher._semantic_edit_coverage(
        ["src/a.py", "src/b.py"],
        workspace=workspace,
        worker_mcp_gate=_gate([_receipt("src/a.py"), _receipt("src/b.py")]),
        granted_tool_names=("aiworkhub_worker_semantic_edit_apply",),
    )

    assert record["coverage_ratio"] == 1.0
    assert record["paths_with_apply"] == 2
    assert record["bytes_changed"] == record["bytes_via_apply"] == 24


# ---------------------------------------------------------------------------
# NF-2026-01222: labels, inherited rework paths and placeholder new files.
# ---------------------------------------------------------------------------

def test_a_run_that_changed_nothing_is_no_changed_paths_whatever_its_ledger(
    tmp_path: Path,
) -> None:
    for gate in (None, _gate([], ok=False), _gate([])):
        record = process_launcher._semantic_edit_coverage(
            [],
            workspace=_workspace(tmp_path, {}, baseline={}),
            worker_mcp_gate=gate,
        )
        assert record["measured"] is False
        assert record["unmeasured_reason"] == "no_changed_paths"
        assert record["coverage_ratio"] is None
        assert record.get("paths_inherited_unchanged") == 0

    # A run that DID change something still names the unverified ledger.
    changed = process_launcher._semantic_edit_coverage(
        ["src/a.py"],
        workspace=_workspace(
            tmp_path, {"src/a.py": b"a" * 20}, baseline={"src/a.py": "old-hash"},
        ),
        worker_mcp_gate=_gate([], ok=False),
    )
    assert changed["unmeasured_reason"] == "ledger_unverified"
    assert changed.get("paths_inherited_unchanged") == 0


def test_every_unmeasured_return_carries_a_zero_inherited_unchanged_count(
    tmp_path: Path,
) -> None:
    seeded = b"s" * 30
    workspace = _workspace(
        tmp_path,
        {"src/a.py": seeded},
        baseline={"src/a.py": hashlib.sha256(seeded).hexdigest()},
        inherited_rework_paths=("src/a.py",),
    )
    legacy = _receipt("src/a.py")
    legacy.pop("path_sha256")

    records = [
        process_launcher._semantic_edit_coverage(
            ["src/a.py"], workspace=workspace, worker_mcp_gate=None,
        ),
        process_launcher._semantic_edit_coverage(
            ["src/a.py"], workspace=workspace, worker_mcp_gate=_gate([legacy]),
        ),
        process_launcher._semantic_edit_coverage(
            ["src/a.py"],
            workspace=workspace,
            worker_mcp_gate=_gate([]),
            runtime_evidence={"observed": True},
        ),
    ]

    assert [row["unmeasured_reason"] for row in records] == [
        "ledger_unverified",
        "receipts_without_path_identifier",
        "applies_observed_outside_the_authenticated_ledger",
    ]
    for row in records:
        assert row["measured"] is False
        assert row.get("paths_inherited_unchanged") == 0


def test_inherited_rework_paths_unchanged_since_seeding_leave_the_denominator(
    tmp_path: Path,
) -> None:
    seeded = b"s" * 300
    seeded_digest = hashlib.sha256(seeded).hexdigest()
    workspace = _workspace(
        tmp_path,
        {
            "src/seeded_mode.py": seeded,
            "src/seeded_bare.py": seeded,
            "src/reworked_raw.py": b"r" * 40,
            "src/reworked_applied.py": b"p" * 60,
            "src/not_inherited.py": seeded,
        },
        baseline={
            # Mode differs from the file on disk: only the content digest counts.
            "src/seeded_mode.py": f"file:600:{seeded_digest}",
            "src/seeded_bare.py": seeded_digest,
            "src/reworked_raw.py": f"file:644:{seeded_digest}",
            "src/reworked_applied.py": f"file:644:{seeded_digest}",
            "src/not_inherited.py": f"file:644:{seeded_digest}",
        },
        inherited_rework_paths=(
            "src/seeded_mode.py",
            "src/seeded_bare.py",
            "src/reworked_raw.py",
            "src/reworked_applied.py",
        ),
    )

    record = process_launcher._semantic_edit_coverage(
        [
            "src/seeded_mode.py",
            "src/seeded_bare.py",
            "src/reworked_raw.py",
            "src/reworked_applied.py",
            "src/not_inherited.py",
        ],
        workspace=workspace,
        worker_mcp_gate=_gate([_receipt("src/reworked_applied.py")]),
        granted_tool_names=("aiworkhub_worker_semantic_edit_apply",),
    )

    assert record["measured"] is True
    assert record["paths_inherited_unchanged"] == 2
    assert record["eligible_paths_count"] == 3
    assert record["paths_with_apply"] == 1
    # An inherited path that differs is ordinary; a non-inherited path equal to
    # its baseline keeps today's accounting.
    assert record["paths_raw_only"] == ["src/not_inherited.py", "src/reworked_raw.py"]
    assert record["undeclared_raw_only"] == [
        "src/not_inherited.py", "src/reworked_raw.py",
    ]
    assert record["declared_exceptions"] == []
    assert record["paths_new_file"] == 0
    assert record["bytes_changed"] == 400
    assert record["bytes_via_apply"] == 60


def test_new_file_is_derived_from_the_empty_placeholder_baseline(
    tmp_path: Path,
) -> None:
    empty = hashlib.sha256(b"").hexdigest()
    workspace = _workspace(
        tmp_path,
        {
            "src/new.py": b"n" * 50,
            "src/also_new.py": b"m" * 20,
            "src/edited.py": b"e" * 10,
        },
        baseline={
            "src/new.py": f"file:644:{empty}",
            "src/also_new.py": None,
            "src/edited.py": "old-hash",
        },
    )

    record = process_launcher._semantic_edit_coverage(
        ["src/new.py", "src/also_new.py", "src/edited.py"],
        workspace=workspace,
        worker_mcp_gate=_gate([_receipt("src/edited.py")]),
        granted_tool_names=("aiworkhub_worker_semantic_edit_apply",),
    )

    assert record["paths_new_file"] == 2
    assert record["eligible_paths_count"] == 1
    assert record["derived_exceptions"] == [
        {
            "path": "src/also_new.py",
            "exception": "new_file",
            "basis": "no_baseline_hash_at_workspace_creation",
            "source": "runtime_derivation",
        },
        {
            "path": "src/new.py",
            "exception": "new_file",
            "basis": "empty_placeholder_at_workspace_creation",
            "source": "runtime_derivation",
        },
    ]
    assert record["undeclared_raw_only"] == []
    assert record["bytes_changed"] == 10
    assert record["coverage_ratio"] == 1.0


# ---------------------------------------------------------------------------
# This is a measurement, not a gate.
# ---------------------------------------------------------------------------

def test_no_acceptance_or_gate_module_reads_the_coverage_record() -> None:
    """The whole point of the card: measure first, never bound what is unmeasured."""

    gate_modules = (
        "process_launcher_accept_review.py",
        "process_launcher_acceptance.py",
        "quality_gates.py",
        "quality_reviewer.py",
        "quality_review_ingest.py",
        "quality_review_scope.py",
        "review_orchestrator.py",
        "review_lifecycle.py",
        "task_engine.py",
        "task_fsm.py",
        "core.py",
    )
    for name in gate_modules:
        path = REPO_ROOT / "src" / "aiworkhub" / name
        if not path.is_file():
            continue
        text = path.read_text(encoding="utf-8")
        assert "semantic_edit_coverage" not in text, name


def test_the_launcher_only_builds_and_records_the_coverage_measurement() -> None:
    package = REPO_ROOT / "src" / "aiworkhub"
    launcher = (package / "process_launcher.py").read_text(encoding="utf-8")
    evidence = (package / "semantic_edit_evidence.py").read_text(encoding="utf-8")
    # The definition lives in semantic_edit_evidence.py; process_launcher.py
    # holds one call and one terminal-event field, plus the guarded fallback
    # record.  No branch, gate, or refusal in either file consults it.
    assert launcher.count("_semantic_edit_coverage(") == 1
    assert evidence.count("def _semantic_edit_coverage(") == 1
    assert launcher.count('"semantic_edit_coverage": semantic_edit_coverage,') == 1
    for refusal in ("raise", "return False", "satisfied"):
        for line in (launcher + "\n" + evidence).splitlines():
            if "semantic_edit_coverage" in line:
                assert refusal not in line
    # NF-2026-00893: the receipt join the measurement counts now DRIVES the
    # review scope.  One shared definition of the bounded receipt list and
    # its per-path grouping serves both the coverage record and the review
    # join, and the launcher calls the join exactly once, to feed the
    # projection that bounds what reviewers are shown -- never a gate.
    assert evidence.count("def _bounded_apply_receipts(") == 1
    assert evidence.count("def _apply_receipts_by_path(") == 1
    assert evidence.count("def semantic_edit_review_joins(") == 1
    assert evidence.count("_bounded_apply_receipts(verification)") == 2
    assert launcher.count("semantic_edit_review_joins(") == 1
    assert launcher.count("quality_review_scope.project_review_scope(") == 1
    assert launcher.count("edit_joins=edit_joins") == 1
    acceptance = (package / "process_launcher_acceptance.py")
    if acceptance.is_file():
        assert "semantic_edit_review_joins" not in acceptance.read_text(encoding="utf-8")


# ---------------------------------------------------------------------------
# Visibility: the terminal-event projection and the fleet KPI.
# ---------------------------------------------------------------------------

def _run(adapter: str, coverage: dict) -> dict:
    return {
        "adapter_id": adapter,
        "state": "review_ready",
        "ai_infra_context": {"semantic_edit_coverage": coverage},
    }


def test_dashboard_projection_carries_counts_without_path_text() -> None:
    projected = dashboard._compact_ai_infra({
        "semantic_edit_coverage": {
            "schema_id": process_launcher.SEMANTIC_EDIT_COVERAGE_SCHEMA_ID,
            "measured": True,
            "unmeasured_reason": "",
            "changed_paths_count": 3,
            "eligible_paths_count": 2,
            "paths_with_apply": 1,
            "paths_raw_only": ["src/secret_layout.py"],
            "paths_raw_only_count": 1,
            "undeclared_raw_only": ["src/secret_layout.py"],
            "undeclared_raw_only_count": 1,
            "bytes_changed": 400,
            "bytes_via_apply": 300,
            "coverage_ratio": 0.75,
            "adapter_semantic_edit_granted": True,
        },
    })

    record = projected["semantic_edit_coverage"]
    assert record["measured"] is True
    assert record["changed_paths_count"] == 3
    assert record["undeclared_raw_only_count"] == 1
    assert record["coverage_ratio"] == 0.75
    assert record["token_savings_claimed"] is False
    assert "src/secret_layout.py" not in json.dumps(projected, sort_keys=True)


def test_kpi_reports_per_adapter_shape_and_keeps_unmeasured_out_of_the_mean() -> None:
    runs = [
        _run("codex_cli", {
            "measured": True, "coverage_ratio": 1.0,
            "changed_paths_count": 2, "paths_with_apply": 2,
            "paths_raw_only_count": 0, "undeclared_raw_only_count": 0,
            "bytes_changed": 100, "bytes_via_apply": 100,
        }),
        _run("codex_cli", {
            "measured": True, "coverage_ratio": 0.0,
            "changed_paths_count": 1, "paths_with_apply": 0,
            "paths_raw_only_count": 1, "undeclared_raw_only_count": 1,
            "bytes_changed": 100, "bytes_via_apply": 0,
        }),
        _run("codex_cli", {
            "measured": True, "coverage_ratio": 0.5,
            "changed_paths_count": 2, "paths_with_apply": 1,
            "paths_raw_only_count": 1, "undeclared_raw_only_count": 0,
            "bytes_changed": 200, "bytes_via_apply": 100,
        }),
        _run("claude_cli", {
            "measured": False, "unmeasured_reason": "ledger_unverified",
        }),
    ]

    kpi = dashboard_kpis._semantic_edit_coverage_kpi(runs)

    assert kpi["measured_runs"] == 3
    assert kpi["unmeasured_runs"] == 1
    assert kpi["unmeasured_reasons"] == {"ledger_unverified": 1}
    assert kpi["semantic_only_attempts"] == 1
    assert kpi["raw_only_attempts"] == 1
    assert kpi["mixed_attempts"] == 1
    assert kpi["undeclared_raw_only"] == 1
    # (1.0 + 0.0 + 0.5) / 3 -- the unmeasured claude run is NOT a fourth 0.
    assert kpi["mean_attempt_coverage"] == 50.0
    assert kpi["byte_coverage_rate"] == 50.0
    assert kpi["token_savings_available"] is False
    by_name = {row["name"]: row for row in kpi["adapters"]}
    assert by_name["codex_cli"]["attempts"] == 3
    assert by_name["codex_cli"]["measured_attempts"] == 3
    assert by_name["codex_cli"]["paths_raw_only"] == 2
    assert by_name["claude_cli"]["measured_attempts"] == 0
    assert by_name["claude_cli"]["unmeasured_reasons"] == {"ledger_unverified": 1}
    assert by_name["claude_cli"]["mean_attempt_coverage"] is None

    missing_runs = [
        _run("codex_cli", {}),
        {
            "adapter_id": "glm_cli",
            "state": "review_ready",
            "ai_infra_context": {},
        },
    ]
    missing_kpi = dashboard_kpis._semantic_edit_coverage_kpi(missing_runs)
    assert missing_kpi["bounded_runs"] == 2
    assert missing_kpi["measured_runs"] == 0
    assert missing_kpi["unmeasured_runs"] == 2
    assert missing_kpi["unmeasured_reasons"] == {
        "semantic_edit_coverage_missing": 2,
    }
    missing_by_name = {row["name"]: row for row in missing_kpi["adapters"]}
    assert missing_by_name["codex_cli"]["unmeasured_attempts"] == 1
    assert missing_by_name["glm_cli"]["unmeasured_reasons"] == {
        "semantic_edit_coverage_missing": 1,
    }
    projection = dashboard._semantic_edit_coverage_projection(
        missing_kpi, ownership="summary",
    )
    assert projection["state"] == "unmeasured"
    assert projection["measured_runs"] == 0
    assert projection["unmeasured_runs"] == 2


def test_kpi_range_count_mixed_adapters_never_claims_token_savings() -> None:
    runs = [
        {
            "adapter_id": "codex_cli",
            "ai_infra_context": {
                "semantic_edit_coverage": {
                    "measured": True,
                    "coverage_ratio": 1.0,
                    "changed_paths_count": 1,
                    "paths_with_apply": 1,
                    "paths_raw_only_count": 0,
                    "bytes_changed": 50,
                    "bytes_via_apply": 50,
                    "range_count": 2,
                },
            },
        },
        {
            "adapter_id": "claude_cli",
            "ai_infra_context": {
                "semantic_edit_coverage": {
                    "measured": True,
                    "coverage_ratio": 0.5,
                    "changed_paths_count": 2,
                    "paths_with_apply": 1,
                    "paths_raw_only_count": 1,
                    "bytes_changed": 100,
                    "bytes_via_apply": 50,
                },
                "semantic_edit": {"range_count": 3},
            },
        },
        {
            "adapter_id": "cursor",
            "ai_infra_context": {
                "semantic_edit_coverage": {
                    "measured": False,
                    "unmeasured_reason": "ledger_unverified",
                },
                "semantic_edit": {"range_count": 9},
            },
        },
    ]
    kpi = dashboard_kpis._semantic_edit_coverage_kpi(runs)
    assert kpi["range_count"] == 5
    assert kpi["token_savings_available"] is False
    assert kpi["cost_savings_available"] is False
    by_name = {row["name"]: row for row in kpi["adapters"]}
    assert by_name["codex_cli"]["range_count"] == 2
    assert by_name["claude_cli"]["range_count"] == 3
    assert by_name["cursor"]["range_count"] == 0


def test_compact_semantic_edit_unknown_is_not_zero() -> None:
    unknown = dashboard._semantic_edit_coverage_projection(None, ownership="summary")
    assert unknown["state"] == "unknown"
    assert unknown["schema_id"] == "aiworkhub.dashboard.semantic_edit_coverage.v1"
    assert "measured_runs" not in unknown
    assert unknown["token_savings_available"] is False
    empty = dashboard._semantic_edit_coverage_projection(
        {"schema_id": "aiworkhub.semantic_edit_coverage.kpi.v1", "bounded_runs": 0},
        ownership="summary",
    )
    assert empty["state"] == "no_sample"
    measured = dashboard._semantic_edit_coverage_projection(
        {
            "schema_id": "aiworkhub.semantic_edit_coverage.kpi.v1",
            "bounded_runs": 2,
            "measured_runs": 1,
            "unmeasured_runs": 1,
            "token_savings_available": True,
        },
        ownership="full",
    )
    assert measured["state"] == "measured"
    assert measured["measured_runs"] == 1
    assert measured["token_savings_available"] is False


def test_recipe_usage_missing_counts_are_unknown_not_zero() -> None:
    unknown = dashboard._project_recipe_usage({"usage": []}, ownership="summary")
    assert unknown["state"] == "unknown"
    assert unknown.get("run_count") != 0
    measured = dashboard._project_recipe_usage(
        {
            "usage": [{"recipe_id": "a", "version": "1"}],
            "usage_totals": {
                "registered_count": 3,
                "used_count": 1,
                "runs": 4,
                "distinct_actors": 1,
                "attributed_runs": 0,
                "unattributed_runs": 4,
            },
        },
        ownership="summary",
    )
    assert measured["state"] == "measured"
    assert measured["unused_count"] == 2
    assert measured["run_count"] == 4
    assert measured["attributed_run_count"] == 0
    assert measured["unattributed_run_count"] == 4
    missing_runs = dashboard._project_recipe_usage(
        {
            "usage": [],
            "usage_totals": {"registered_count": 2, "used_count": 0},
        },
        ownership="summary",
    )
    assert missing_runs["run_count"] == "unknown"
    assert missing_runs["distinct_actor_count"] == "unknown"
    assert missing_runs["unused_count"] == 2


def test_provider_skills_payload_projects_shared_selection_injection_receipts(
    tmp_path: Path, monkeypatch
) -> None:
    receipts = [{"identity": "commit-msg-check", "task_id": "T1"}]
    api = dashboard._load_skill_registry_api()
    assert api is not None
    store = SimpleNamespace(
        load_registry=lambda repo_root: api.SkillRegistry(),
        list_selections=lambda repo_root, limit=100: list(receipts),
    )
    monkeypatch.setattr(dashboard, "_load_skill_registry_store", lambda: store)
    provider = dashboard.DashboardProvider(repo_root=tmp_path)
    payload = provider.get_skills_projection_input()
    assert isinstance(payload, dict)
    assert payload["selection_injection_receipts"] == receipts
    assert "selections" not in payload
    assert "invocations" not in payload
    projected = dashboard._project_skills(
        payload, ownership="full", input_state="present"
    )
    assert projected["selection_injection"]["state"] == "measured"
    assert projected["selection_injection"]["count"] == 1
    assert projected["outcome"]["state"] == "no_sample"


def test_provider_skills_payload_measured_empty_receipt_store(
    tmp_path: Path, monkeypatch
) -> None:
    api = dashboard._load_skill_registry_api()
    assert api is not None
    store = SimpleNamespace(
        load_registry=lambda repo_root: api.SkillRegistry(),
        list_selections=lambda repo_root, limit=100: [],
    )
    monkeypatch.setattr(dashboard, "_load_skill_registry_store", lambda: store)
    payload = dashboard.DashboardProvider(repo_root=tmp_path).get_skills_projection_input()
    projected = dashboard._project_skills(
        payload, ownership="full", input_state="present"
    )
    assert projected["selection_injection"] == {
        "state": "measured",
        "count": 0,
        "returned_count": 0,
        "denominator": 0,
        "items": [],
        "truncated": False,
    }


def test_provider_skills_payload_durable_zero_row_receipt_table_is_measured(
    tmp_path: Path, monkeypatch
) -> None:
    api = dashboard._load_skill_registry_api()
    assert api is not None
    db_path = tmp_path / "skills.sqlite"
    conn = sqlite3.connect(db_path)
    conn.execute("CREATE TABLE skill_selection_receipts (task_id TEXT)")
    conn.commit()
    conn.close()
    store = SimpleNamespace(
        load_registry=lambda repo_root: api.SkillRegistry(),
        list_selections=lambda repo_root, limit=100: [],
        _db_path=lambda repo_root: db_path,
        connect_readonly=sqlite3.connect,
    )
    monkeypatch.setattr(dashboard, "_load_skill_registry_store", lambda: store)
    payload = dashboard.DashboardProvider(repo_root=tmp_path).get_skills_projection_input()
    assert type(payload).__name__ == "SkillRegistry"
    assert list(payload) == []
    projected = dashboard._project_skills(
        payload, ownership="full", input_state="present"
    )
    assert projected["selection_injection"]["state"] == "measured"
    assert projected["selection_injection"]["count"] == 0


def test_provider_skills_payload_missing_store_is_unknown(
    tmp_path: Path,
) -> None:
    provider = dashboard.DashboardProvider(repo_root=tmp_path)
    payload = provider.get_skills_projection_input()
    projected = dashboard._project_skills(
        payload, ownership="full", input_state="present"
    )
    assert projected["state"] == "no_sample"
    assert projected.get("count", "unknown") == "unknown"
    assert projected["selection_injection"]["state"] == "unknown"
    assert projected["selection_injection"]["denominator"] == "unknown"


def test_skill_adoption_preserves_multiple_exact_active_reasons(monkeypatch) -> None:
    records = [
        SimpleNamespace(lifecycle_state=SimpleNamespace(value="active"), reason="z_reason"),
        SimpleNamespace(lifecycle_state=SimpleNamespace(value="active"), reason="a_reason"),
    ]
    api = SimpleNamespace(
        independent_accepted_evidence_count=lambda record: 0,
        independent_accepted_actor_ids=lambda record: (),
    )
    monkeypatch.setattr(
        dashboard,
        "_skill_injectability",
        lambda api, record: (False, record.reason),
    )
    projected = dashboard._project_skill_adoption(api, records, truncated=False)
    assert projected["active_non_injectable_reasons"] == ["a_reason", "z_reason"]
    assert projected["active_non_injectable_reasons_truncated"] is False
    assert projected["active_non_injectable_reason"] == ""
