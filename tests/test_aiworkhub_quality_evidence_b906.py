from __future__ import annotations

import importlib
import json
import sys
from pathlib import Path

import pytest
from production_card import production_cards  # noqa: F401 - session fixture

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

qe = importlib.import_module("aiworkhub.quality_evidence")


def _repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    return repo


# --- detection ---------------------------------------------------------


def test_detect_languages_exact_manifest(tmp_path):
    repo = _repo(tmp_path)
    (repo / "pyproject.toml").write_text("[project]\nname='x'\n", encoding="utf-8")
    langs = qe.detect_languages(repo)
    assert langs["python"] is True
    assert langs["node"] is False


def test_detect_declared_tools_exact_config(tmp_path):
    repo = _repo(tmp_path)
    (repo / "pytest.ini").write_text("[pytest]\n", encoding="utf-8")
    declared = qe.detect_declared_tools(repo)
    assert declared["pytest"] is True
    assert declared["eslint"] is False


def test_zero_config_profile_never_installs(tmp_path):
    repo = _repo(tmp_path)
    (repo / "package.json").write_text("{}", encoding="utf-8")
    profile = qe.build_zero_config_profile(repo)
    assert profile["languages"]["node"] is True
    # runnable_tools only includes tools that are both declared AND installed
    for tool in profile["runnable_tools"]:
        assert profile["declared_tools"][tool] is True
        assert profile["installed_tools"][tool] is True


# --- status semantics ----------------------------------------------------


def test_not_available_is_never_passed():
    check = qe.EvidenceCheck(check_id="x", kind="test", status=qe.STATUS_NOT_AVAILABLE)
    d = check.to_dict()
    assert d["status"] == qe.STATUS_NOT_AVAILABLE
    assert d["status"] != qe.STATUS_PASSED


def test_invalid_status_rejected():
    with pytest.raises(qe.MalformedConfigError):
        qe.EvidenceCheck(check_id="x", kind="test", status="bogus")


def test_missing_command_binary_is_not_available(tmp_path):
    repo = _repo(tmp_path)
    (repo / ".aiworkhub").mkdir()
    (repo / ".aiworkhub" / "quality.json").write_text(
        json.dumps({"checks": [{"id": "nope", "kind": "test", "command": ["definitely-not-a-real-binary-xyz"]}]}),
        encoding="utf-8",
    )
    checks = qe.run_declared_checks(repo)
    assert len(checks) == 1
    assert checks[0].status == qe.STATUS_NOT_AVAILABLE


def test_passing_command_reports_passed(tmp_path):
    repo = _repo(tmp_path)
    (repo / ".aiworkhub").mkdir()
    (repo / ".aiworkhub" / "quality.json").write_text(
        json.dumps({"checks": [{"id": "true-check", "kind": "build", "command": ["python3", "-c", "pass"]}]}),
        encoding="utf-8",
    )
    checks = qe.run_declared_checks(repo)
    assert checks[0].status == qe.STATUS_PASSED


def test_failing_command_reports_failed(tmp_path):
    repo = _repo(tmp_path)
    (repo / ".aiworkhub").mkdir()
    (repo / ".aiworkhub" / "quality.json").write_text(
        json.dumps({"checks": [{"id": "fail-check", "kind": "test", "command": ["python3", "-c", "import sys; sys.exit(1)"]}]}),
        encoding="utf-8",
    )
    checks = qe.run_declared_checks(repo)
    assert checks[0].status == qe.STATUS_FAILED


# --- malformed config: fail closed --------------------------------------


def test_malformed_json_fails_closed(tmp_path):
    repo = _repo(tmp_path)
    (repo / ".aiworkhub").mkdir()
    (repo / ".aiworkhub" / "quality.json").write_text("{not json", encoding="utf-8")
    with pytest.raises(qe.MalformedConfigError):
        qe.load_repo_config(repo)


def test_config_not_object_fails_closed(tmp_path):
    repo = _repo(tmp_path)
    (repo / ".aiworkhub").mkdir()
    (repo / ".aiworkhub" / "quality.json").write_text("[]", encoding="utf-8")
    with pytest.raises(qe.MalformedConfigError):
        qe.load_repo_config(repo)


def test_checks_not_array_fails_closed(tmp_path):
    repo = _repo(tmp_path)
    (repo / ".aiworkhub").mkdir()
    (repo / ".aiworkhub" / "quality.json").write_text(json.dumps({"checks": "nope"}), encoding="utf-8")
    with pytest.raises(qe.MalformedConfigError):
        qe.load_repo_config(repo)


def test_check_missing_id_fails_closed(tmp_path):
    repo = _repo(tmp_path)
    (repo / ".aiworkhub").mkdir()
    (repo / ".aiworkhub" / "quality.json").write_text(
        json.dumps({"checks": [{"kind": "test", "command": ["echo"]}]}), encoding="utf-8"
    )
    with pytest.raises(qe.MalformedConfigError):
        qe.load_repo_config(repo)


def test_check_invalid_kind_fails_closed(tmp_path):
    repo = _repo(tmp_path)
    (repo / ".aiworkhub").mkdir()
    (repo / ".aiworkhub" / "quality.json").write_text(
        json.dumps({"checks": [{"id": "x", "kind": "not_a_kind", "command": ["echo"]}]}), encoding="utf-8"
    )
    with pytest.raises(qe.MalformedConfigError):
        qe.load_repo_config(repo)


def test_missing_config_is_empty_not_error(tmp_path):
    repo = _repo(tmp_path)
    config = qe.load_repo_config(repo)
    assert config == {"checks": []}


def test_missing_or_empty_config_status_is_explicitly_unverified(tmp_path):
    repo = _repo(tmp_path)
    assert qe.repo_config_status(repo) == {
        "config_present": False,
        "declared_check_count": 0,
        "status": "unverified",
        "reason": "quality_config_missing",
    }
    (repo / ".aiworkhub").mkdir()
    (repo / ".aiworkhub" / "quality.json").write_text(
        json.dumps({"checks": []}), encoding="utf-8"
    )
    assert qe.repo_config_status(repo) == {
        "config_present": True,
        "declared_check_count": 0,
        "status": "unverified",
        "reason": "quality_checks_empty",
    }


def test_portable_python_placeholder_uses_current_interpreter(tmp_path):
    repo = _repo(tmp_path)
    (repo / ".aiworkhub").mkdir()
    (repo / ".aiworkhub" / "quality.json").write_text(
        json.dumps(
            {
                "checks": [
                    {
                        "id": "portable-python",
                        "kind": "test",
                        "command": ["{python}", "-c", "raise SystemExit(0)"],
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    checks = qe.run_declared_checks(repo)
    assert checks[0].status == qe.STATUS_PASSED


def test_evidence_packet_never_reports_missing_policy_as_green(tmp_path):
    repo = _repo(tmp_path)
    packet = qe.build_evidence_packet(repo)
    assert packet["ok"] is False
    assert packet["status"] == "unverified"
    assert packet["repository_quality_policy"]["reason"] == "quality_config_missing"


# --- command array safety (shell=False only) ----------------------------


def test_command_must_be_array_of_strings_not_shell_string(tmp_path):
    repo = _repo(tmp_path)
    (repo / ".aiworkhub").mkdir()
    (repo / ".aiworkhub" / "quality.json").write_text(
        json.dumps({"checks": [{"id": "x", "kind": "test", "command": "echo hi"}]}), encoding="utf-8"
    )
    with pytest.raises(qe.MalformedConfigError):
        qe.load_repo_config(repo)


def test_command_empty_array_rejected(tmp_path):
    repo = _repo(tmp_path)
    (repo / ".aiworkhub").mkdir()
    (repo / ".aiworkhub" / "quality.json").write_text(
        json.dumps({"checks": [{"id": "x", "kind": "test", "command": []}]}), encoding="utf-8"
    )
    with pytest.raises(qe.MalformedConfigError):
        qe.load_repo_config(repo)


def test_shell_metacharacters_not_interpreted(tmp_path):
    # A shell string would expand `$(...)`; as an argv array it must be a
    # literal argument passed to the (nonexistent) binary, never executed.
    repo = _repo(tmp_path)
    marker = tmp_path / "should_not_exist.txt"
    (repo / ".aiworkhub").mkdir()
    (repo / ".aiworkhub" / "quality.json").write_text(
        json.dumps(
            {
                "checks": [
                    {
                        "id": "x",
                        "kind": "test",
                        "command": ["echo", f"$(touch {marker})"],
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    qe.run_declared_checks(repo)
    assert not marker.exists()


# --- adapter normalization ------------------------------------------------


def test_adapt_sarif_no_results_is_passed():
    doc = {"runs": [{"results": []}]}
    check = qe.adapt_sarif("sarif-check", doc)
    assert check.status == qe.STATUS_PASSED


def test_adapt_sarif_with_results_is_failed():
    doc = {
        "runs": [
            {
                "results": [
                    {"locations": [{"physicalLocation": {"artifactLocation": {"uri": "a.py"}}}]}
                ]
            }
        ]
    }
    check = qe.adapt_sarif("sarif-check", doc)
    assert check.status == qe.STATUS_FAILED
    assert check.affected_paths == ("a.py",)


def test_adapt_junit_xml_all_pass():
    xml = '<testsuite tests="2" failures="0" errors="0"></testsuite>'
    check = qe.adapt_junit_xml("junit-check", xml)
    assert check.status == qe.STATUS_PASSED


def test_adapt_junit_xml_with_failure():
    xml = (
        '<testsuite tests="1" failures="1" errors="0">'
        '<testcase classname="mod.Test" name="t"><failure/></testcase>'
        "</testsuite>"
    )
    check = qe.adapt_junit_xml("junit-check", xml)
    assert check.status == qe.STATUS_FAILED
    assert "mod.Test" in check.affected_paths


def test_adapt_junit_xml_malformed_is_failed():
    check = qe.adapt_junit_xml("junit-check", "<not-xml")
    assert check.status == qe.STATUS_FAILED


def test_adapt_junit_xml_zero_tests_is_not_available_not_skipped():
    # A report that ran but exercised no tests is the absence of evidence, not
    # a pass. STATUS_NOT_AVAILABLE blocks a mandatory test check on both fold
    # paths; the old STATUS_SKIPPED blocked on only one, so they disagreed.
    xml = '<testsuite tests="0" failures="0" errors="0"></testsuite>'
    check = qe.adapt_junit_xml("junit-check", xml)
    assert check.status == qe.STATUS_NOT_AVAILABLE
    assert check.status != qe.STATUS_SKIPPED
    assert check.error == "junit_zero_tests"


def test_junit_zero_tests_blocks_on_both_fold_paths():
    # A zero-test report must satisfy no mandatory test check: NOT_AVAILABLE
    # blocks on the main declared-check path AND on the combined-tree path, so
    # the two paths agree on blocking (STATUS_SKIPPED blocked on only one).
    zero = qe.adapt_junit_xml(
        "suite", '<testsuite tests="0" failures="0" errors="0"></testsuite>'
    )
    mechanical = qe.fold_quality_verdict(
        [zero], risk_profile=qe.resolve_risk_profile("low")
    )
    assert "suite" in mechanical["blocking_evidence"]
    assert mechanical["passed"] is False
    combined = qe.fold_quality_verdict(
        [],
        risk_profile=qe.resolve_risk_profile("medium"),
        combined_tree_checks=[zero],
    )
    assert "combined_tree:suite" in combined["blocking_evidence"]


def test_adapt_coverage_summary_passes_threshold():
    doc = {"total": {"lines": {"pct": 85.0}}}
    check = qe.adapt_coverage_summary("cov", doc, min_percent=80.0)
    assert check.status == qe.STATUS_PASSED


def test_adapt_coverage_summary_below_threshold_fails():
    doc = {"total": {"lines": {"pct": 40.0}}}
    check = qe.adapt_coverage_summary("cov", doc, min_percent=80.0)
    assert check.status == qe.STATUS_FAILED


def test_adapt_coverage_summary_missing_field_not_available():
    check = qe.adapt_coverage_summary("cov", {})
    assert check.status == qe.STATUS_NOT_AVAILABLE


def test_adapt_benchmark_json_with_entries():
    doc = {"benchmarks": [{"name": "b1"}]}
    check = qe.adapt_benchmark_json("bench", doc)
    assert check.status == qe.STATUS_PASSED


def test_adapt_benchmark_json_missing_field_not_available():
    check = qe.adapt_benchmark_json("bench", {})
    assert check.status == qe.STATUS_NOT_AVAILABLE


def test_adapt_ai_reviewer_findings_bounded():
    findings = [{"file": f"f{i}.py"} for i in range(100)]
    check = qe.adapt_ai_reviewer_findings("ai-review", findings, max_findings=10)
    assert "10 bounded" in check.summary
    assert check.status == qe.STATUS_FAILED


def test_adapt_ai_reviewer_findings_empty_is_passed():
    check = qe.adapt_ai_reviewer_findings("ai-review", [])
    assert check.status == qe.STATUS_PASSED


# --- risk-based optional gates: absence != failure, absence != pass -----


def test_optional_gate_missing_binary_not_available(tmp_path):
    repo = _repo(tmp_path)
    check = qe.optional_gate_status(repo, "codeql")
    assert check.status in {qe.STATUS_NOT_AVAILABLE, qe.STATUS_SKIPPED}
    assert check.status != qe.STATUS_PASSED
    assert check.status != qe.STATUS_FAILED


def test_optional_gate_unknown_gate_rejected(tmp_path):
    repo = _repo(tmp_path)
    with pytest.raises(qe.MalformedConfigError):
        qe.optional_gate_status(repo, "not-a-real-gate")


# --- quality_reviewer contract: read-only, cannot mutate ------------------


def test_quality_reviewer_contract_is_read_only():
    contract = qe.quality_reviewer_contract()
    assert contract["read_only"] is True
    assert contract["can_mutate_repo"] is False


# --- full evidence packet -------------------------------------------------


def test_build_evidence_packet_shape(tmp_path):
    repo = _repo(tmp_path)
    packet = qe.build_evidence_packet(repo, changed_paths=["a.py"])
    assert packet["schema_id"] == qe.SCHEMA_ID
    assert "profile" in packet
    assert "declared_checks" in packet
    assert "optional_gates" in packet
    assert packet["quality_reviewer_contract"]["can_mutate_repo"] is False


def test_build_evidence_packet_malformed_config_surfaces_error(tmp_path):
    repo = _repo(tmp_path)
    (repo / ".aiworkhub").mkdir()
    (repo / ".aiworkhub" / "quality.json").write_text("{bad json", encoding="utf-8")
    packet = qe.build_evidence_packet(repo)
    assert packet["declared_checks"] == []
    assert packet["config_error"]


def test_build_evidence_packet_never_executes_declared_commands(tmp_path, monkeypatch):
    """READ-ONLY contract: aiworkhub_quality_evidence_packet must never run a
    repo-declared command. Only aiworkhub_quality_run_checks (run_declared_checks)
    may call subprocess.run. A marker file the declared command would create
    if executed must never appear, and subprocess.run itself must never be
    invoked while building the packet."""

    repo = _repo(tmp_path)
    marker = tmp_path / "should_not_run.txt"
    (repo / ".aiworkhub").mkdir()
    (repo / ".aiworkhub" / "quality.json").write_text(
        json.dumps(
            {
                "checks": [
                    {
                        "id": "would-run",
                        "kind": "build",
                        "command": ["python3", "-c", f"open({str(marker)!r}, 'w').close()"],
                    }
                ]
            }
        ),
        encoding="utf-8",
    )

    calls: list[object] = []
    monkeypatch.setattr(qe.subprocess, "run", lambda *a, **k: calls.append((a, k)))

    packet = qe.build_evidence_packet(repo)

    assert calls == []
    assert not marker.exists()
    assert len(packet["declared_checks"]) == 1
    declared = packet["declared_checks"][0]
    assert declared["check_id"] == "would-run"
    assert declared["status"] == qe.STATUS_SKIPPED
    assert declared["command"] == ["python3", "-c", f"open({str(marker)!r}, 'w').close()"]


def test_declared_check_descriptors_never_executes(tmp_path, monkeypatch):
    repo = _repo(tmp_path)
    (repo / ".aiworkhub").mkdir()
    (repo / ".aiworkhub" / "quality.json").write_text(
        json.dumps({"checks": [{"id": "x", "kind": "lint", "command": ["definitely-not-a-real-binary"]}]}),
        encoding="utf-8",
    )
    monkeypatch.setattr(
        qe.subprocess, "run", lambda *a, **k: (_ for _ in ()).throw(AssertionError("must not execute"))
    )
    descriptors = qe.declared_check_descriptors(repo)
    assert len(descriptors) == 1
    assert descriptors[0].status == qe.STATUS_SKIPPED


# --- the review_ready risk observation (audit 2026-09-08, problem 3) --------
#
# Measured before this existed:
# ``terminal_review.quality_gate.risk_profile.effective_tier`` was ``low`` in
# 1,370 of 1,370 review_ready gates that carried a profile, because the
# finalizer ran the gate with NO risk signals at all -- so every manager had to
# predict the tier, and therefore the reviewer lens set, by hand. The
# reachability observation had been evaluated in 0 of 299 accepts.


def _code_card() -> dict:
    return {"task_id": "T-1", "task_type": "code", "validation": ["pytest -q"]}


def test_known_bug_check_labels_skip_truthfully(tmp_path: Path):
    (tmp_path / "big.py").write_text("# " + "x" * 10_417_919, encoding="utf-8")
    checks = qe.run_builtin_static_checks(tmp_path, changed_paths=["big.py"])
    check = next(row for row in checks if row.check_id == "builtin:known_bug_patterns")
    assert check.status == qe.STATUS_FAILED
    assert check.error == "known_bug_scan_skipped_uninspected_source"
    assert "file_exceeds_max_bytes" in check.summary
    assert "skipped_paths" in check.summary


def test_read_only_code_card_without_candidate_paths_has_no_code_risk(production_cards):  # noqa: F811
    card = production_cards.card(read_only=True, validation=[])

    assert qe.derive_risk_signals(card, []) == []
    assert qe.derive_risk_signals(card, ["src/changed.py"]) == [
        "code_change",
        "missing_validation",
    ]


def test_review_ready_risk_observation_names_the_tier_and_its_lenses(production_cards):  # noqa: F811
    card = production_cards.card()
    observation = qe.review_ready_risk_observation(
        card,
        ["src/aiworkhub/process_launcher.py", "src/aiworkhub/task_store.py"],
    )

    assert observation["schema_id"] == qe.REVIEW_READY_RISK_SCHEMA_ID
    assert observation["error"] == ""
    # Exactly what resolve_risk_profile derives from the same signals.
    profile = qe.resolve_risk_profile(
        qe.RISK_LOW, signals=qe.derive_risk_signals(card, [
            "src/aiworkhub/process_launcher.py", "src/aiworkhub/task_store.py",
        ])
    )
    assert observation["effective_tier"] == profile["effective_tier"]
    assert observation["required_reviewer_lenses"] == (
        profile["required_reviewer_lenses"]
    )
    assert observation["effective_tier"] != qe.RISK_LOW
    assert observation["changed_path_count"] == 2


def test_review_ready_risk_observation_reports_its_own_failure_never_raises():
    """Describing a candidate must never fail a finalization."""
    observation = qe.review_ready_risk_observation(
        _code_card(), ["src/x.py"], requested_risk_tier="not-a-tier"
    )
    assert observation["error"].startswith("MalformedConfigError:")
    assert observation["effective_tier"] == ""
    assert observation["required_reviewer_lenses"] == []


def test_review_ready_gate_records_the_tier_without_enforcing_the_review_half(
    tmp_path,
):
    """The record grows; the bar does not move.

    The reviewer/approval/combined-tree requirements are decidable only at
    acceptance, where the receipts and the verified manager exist. Enforcing
    them at review_ready would refuse every medium-and-higher candidate for
    evidence that cannot exist yet -- so this call refuses exactly what the
    old low-tier call refused, and names the true tier while doing it.
    """
    repo = _repo(tmp_path)
    (repo / "src").mkdir()
    (repo / "src" / "process_launcher.py").write_text("x = 1\n", encoding="utf-8")

    gate = qe.run_review_ready_quality_gate(
        repo, card=_code_card(), changed_paths=["src/process_launcher.py"]
    )

    assert gate["passed"] is True
    assert gate["review_meta_gates_enforced"] is False
    profile = gate["review_risk_profile"]
    assert profile["effective_tier"] != qe.RISK_LOW
    assert profile["required_reviewer_lenses"]
    # The REPORTED profile is the complete one -- the tier and lens set a
    # manager needs -- while the fold that decided ``passed`` was the
    # mechanical half only.
    assert gate["risk_profile"]["effective_tier"] == profile["effective_tier"]
    assert gate["risk_profile"]["required_reviewer_lenses"] == (
        profile["required_reviewer_lenses"]
    )
    assert "required_reviewer_missing:correctness" not in (
        gate.get("blocking_checks") or []
    )
    assert "combined_tree_evidence_missing" not in (gate.get("blocking_checks") or [])


def test_review_ready_gate_records_reachability_as_not_evaluated(tmp_path):
    """Unavailable inputs are recorded as unevaluated, never as all-reachable.

    Measured: the reachability observation had been evaluated in 0 of 299
    accepts, and read as silence rather than as "not measured".
    """
    repo = _repo(tmp_path)
    (repo / "src").mkdir()
    (repo / "src" / "service.py").write_text("x = 1\n", encoding="utf-8")

    gate = qe.run_review_ready_quality_gate(
        repo, card=_code_card(), changed_paths=["src/service.py"]
    )

    assert gate["reachability"]["evaluated"] is False
    assert gate["reachability"]["reason"] == "reachability_inputs_unavailable"
    assert gate["reachability"]["all_reachable"] is None
    assert gate["reachability"]["blocking"] is False


def test_review_ready_gate_reports_reachability_when_inputs_exist(tmp_path):
    repo = _repo(tmp_path)
    (repo / "src").mkdir()
    (repo / "src" / "service.py").write_text("x = 1\n", encoding="utf-8")

    gate = qe.run_review_ready_quality_gate(
        repo,
        card=_code_card(),
        changed_paths=["src/service.py"],
        reachability_inputs={
            "changed_symbols": [{"symbol": "orphan", "path": "src/service.py"}],
            "call_edges": [],
            "reference_edges": [],
            "entry_points": ["main"],
        },
    )

    assert gate["reachability"]["evaluated"] is True
    # An unreachable addition is NAMED, never a gate failure.
    assert gate["reachability"]["blocking"] is False
    assert gate["passed"] is True


def test_completion_gate_still_enforces_the_review_half_by_default(tmp_path):
    """``accept_review`` keeps running the FULL profile: the review-ready fold
    is an explicit opt-out, not a new default."""
    repo = _repo(tmp_path)
    (repo / "src").mkdir()
    (repo / "src" / "service.py").write_text("x = 1\n", encoding="utf-8")

    gate = qe.run_completion_quality_gate(
        repo,
        changed_paths=["src/service.py"],
        requested_risk_tier=qe.RISK_MEDIUM,
    )

    assert gate["review_meta_gates_enforced"] is True
    assert gate["passed"] is False
    blockers = gate["blocking_checks"]
    assert "required_reviewer_missing:correctness" in blockers
    assert "combined_tree_evidence_missing" in blockers
