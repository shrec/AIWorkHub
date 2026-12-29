"""Audit of ``process_launcher_accept_review.py`` lines 1-4537 (accept evidence).

Every ``xfail`` below asserts the CORRECT behaviour through a function the
production accept/preview path calls, and sits beside a passing control with the
same setup and a neighbouring input that already works. ``strict=True`` plus
``raises=AssertionError`` means an unrelated crash can never pass as the defect,
and a fix turns the xfail into a failure that says "remove the marker".

The remaining tests cover branches of the same range that no other test pins.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

import pytest

from aiworkhub import card_contract_advice as cca
from aiworkhub import process_launcher_accept_review as par
from aiworkhub import quality_evidence, review_orchestrator

# --------------------------------------------------------------------------- #
# Shared setup
# --------------------------------------------------------------------------- #

GLOBAL_CEILING = 120


def _own_limited_path() -> str:
    """One module the card-contract advice gives a limit of its own."""
    return sorted(cca.MODULE_OWN_LIMITS)[0]


def _ratchet_repo(tmp_path: Path, own_path: str, own_limit: int) -> Path:
    repo = tmp_path / "repo"
    (repo / "tests").mkdir(parents=True)
    (repo / "tests" / "test_module_size_ratchet.py").write_text(
        f"MAX_AIWORKHUB_MODULE_LINES = {GLOBAL_CEILING}\n", encoding="utf-8"
    )
    own_test, own_name = cca.MODULE_OWN_LIMITS[own_path]
    own_file = repo / own_test
    own_file.parent.mkdir(parents=True, exist_ok=True)
    own_file.write_text(f"{own_name} = {own_limit}\n", encoding="utf-8")
    return repo


def _workspace(tmp_path: Path, files: dict[str, int]) -> Path:
    workspace = tmp_path / "ws"
    for relative, lines in files.items():
        target = workspace / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("x = 1\n" * lines, encoding="utf-8")
    return workspace


FINDING = {"id": "F1", "severity": "low", "disposition": "defect"}
FINDING_ID = "reviewer:correctness:F1"


def _reviewer_row(
    request_id: str,
    lens: str,
    findings: list[dict[str, Any]] | None = None,
    **overrides: Any,
) -> dict[str, Any]:
    """The shape ``reviewer_evidence`` returns for one usable, receipted reviewer."""
    row: dict[str, Any] = {
        "task_id": f"QR-{lens}",
        "lens": lens,
        "packet_sha256": "",
        "terminal_substatus": "review_ready",
        "receipt": {"report": {"lens": lens, "findings": list(findings or [])}},
        "request_id": request_id,
        "state": "review_ready",
        "usable": True,
        "attempt_count": 1,
        "running": False,
        "running_request_id": "",
        "state_unknown": False,
        "state_unknown_cause": "",
    }
    row.update(overrides)
    return row


class _LedgerManager:
    """The two ledger reads ``reviewer_evidence`` makes, counted."""

    def __init__(self, repo: Path, ledgers: dict[str, list[dict[str, Any]]]) -> None:
        self.repo = repo
        self._ledgers = ledgers
        self.event_reads: list[str] = []

    def _latest_by_request(self) -> dict[str, dict[str, Any]]:
        return {rid: dict(events[-1]) for rid, events in self._ledgers.items()}

    def _request_events(self, request_id: str) -> list[dict[str, Any]]:
        self.event_reads.append(request_id)
        return [dict(event) for event in self._ledgers.get(request_id, [])]


# --------------------------------------------------------------------------- #
# AUDIT 1 (medium): the accept ratchet ignores a module's own, lower limit
# --------------------------------------------------------------------------- #


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason=(
        "AUDIT medium src/aiworkhub/process_launcher_accept_review.py:255 "
        "module_size_ratchet_blockers applies only the global ceiling, never the "
        "lower MODULE_OWN_LIMITS limit that card_contract_advice._effective_module_limit "
        "applies; a card growing a module past its own limit but under the global "
        "ceiling clears the early check in accept_review (:7085), "
        "process_launcher_accept_static_first.py:41 and is merged over a red "
        "extraction-seam test"
    ),
)
def test_ratchet_blocker_applies_the_modules_own_limit(tmp_path: Path) -> None:
    own_path = _own_limited_path()
    repo = _ratchet_repo(tmp_path, own_path, own_limit=50)
    workspace = _workspace(tmp_path, {own_path: 80})
    assert GLOBAL_CEILING > 80 > 50

    blockers = par.module_size_ratchet_blockers(repo, workspace, [own_path])

    assert [blocker["kind"] for blocker in blockers] == ["module_size_ratchet_exceeded"]


def test_ratchet_blocker_control_same_setup_at_and_over_the_limits(tmp_path: Path) -> None:
    own_path = _own_limited_path()
    repo = _ratchet_repo(tmp_path, own_path, own_limit=50)
    # The advisory reader sees the own limit, so the setup itself is right.
    assert cca._effective_module_limit(repo, own_path)[0] == 50

    within = _workspace(tmp_path / "within", {own_path: 40})
    assert par.module_size_ratchet_blockers(repo, within, [own_path]) == []

    over_global = _workspace(tmp_path / "over", {"src/aiworkhub/other.py": GLOBAL_CEILING + 10})
    blockers = par.module_size_ratchet_blockers(repo, over_global, ["src/aiworkhub/other.py"])
    assert [blocker["kind"] for blocker in blockers] == ["module_size_ratchet_exceeded"]


# --------------------------------------------------------------------------- #
# AUDIT 2 (low): one named reviewer id given twice doubles its finding counts
# --------------------------------------------------------------------------- #


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason=(
        "AUDIT low src/aiworkhub/process_launcher_accept_review.py:1674 "
        "select_accept_reviewer_set does not de-duplicate manager-named "
        "reviewer_request_ids, so the same row is selected twice and every finding "
        "id counts 2: validate_manager_correction (:2332) then refuses it "
        "finding_id_ambiguous and _refinement_blockers (:1151) never lifts it; "
        "accept_review (:5574) passes the list through unchanged"
    ),
)
def test_a_reviewer_named_twice_counts_each_finding_once() -> None:
    rows = [_reviewer_row("rq-1", "correctness", [FINDING])]

    _findings, counts = par._correctable_findings(rows, ["rq-1", "rq-1"])

    assert counts == {FINDING_ID: 1}


@pytest.mark.parametrize("named", [None, ["rq-1"]])
def test_a_reviewer_named_once_or_defaulted_counts_each_finding_once(named: Any) -> None:
    rows = [_reviewer_row("rq-1", "correctness", [FINDING])]

    findings, counts = par._correctable_findings(rows, named)

    assert counts == {FINDING_ID: 1}
    assert findings[FINDING_ID]["reviewer_request_id"] == "rq-1"


# --------------------------------------------------------------------------- #
# AUDIT 3 (low): an unknown reviewer of one lens makes another lens "unknown"
# --------------------------------------------------------------------------- #


def _unknown_row(lens: str) -> dict[str, Any]:
    return _reviewer_row(
        "rq-unknown",
        lens,
        None,
        receipt=None,
        state=par.REVIEWER_STATE_UNKNOWN,
        usable=False,
        state_unknown=True,
        state_unknown_cause=par.REVIEWER_NO_STATEFUL_ROW_CAUSE,
    )


def _lens_kinds(reviewers: list[dict[str, Any]], required: list[str]) -> dict[str, str]:
    fold = par.fold_accept_blockers(
        reviewers=reviewers,
        reviewer_request_ids=None,
        risk_profile={"required_reviewer_lenses": required},
        terminal_substatus="review_ready",
    )
    return {
        str(blocker["lens"]): str(blocker["kind"])
        for blocker in fold["blockers"]
        if blocker.get("lens")
    }


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason=(
        "AUDIT low src/aiworkhub/process_launcher_accept_review.py:3784 "
        "fold_accept_blockers takes state_unknown from ANY reviewer row, so a "
        "security reviewer whose ledger has no stateful row makes the correctness "
        "lens, which has no reviewer at all, report reviewer_state_unknown instead "
        "of required_reviewer_missing; accept_preview and accept_review then tell "
        "the manager to wait rather than launch the missing reviewer"
    ),
)
def test_unknown_state_of_one_lens_does_not_hide_a_missing_other_lens() -> None:
    kinds = _lens_kinds([_unknown_row("security")], ["correctness", "security"])

    assert kinds == {
        "correctness": "required_reviewer_missing",
        "security": "reviewer_state_unknown",
    }


def test_unknown_state_of_the_required_lens_itself_is_reported_unknown() -> None:
    assert _lens_kinds([_unknown_row("correctness")], ["correctness"]) == {
        "correctness": "reviewer_state_unknown"
    }


def test_no_reviewer_at_all_for_a_required_lens_is_reported_missing() -> None:
    assert _lens_kinds([], ["correctness", "security"]) == {
        "correctness": "required_reviewer_missing",
        "security": "required_reviewer_missing",
    }


# --------------------------------------------------------------------------- #
# AUDIT 4 (low): the predecessor's reviewer children are scanned twice
# --------------------------------------------------------------------------- #


def _scan_counter(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    scans: list[str] = []

    def _fake(repo: Any, parent_task_id: str, parent_request_id: str, **_kw: Any) -> list[Any]:
        scans.append(str(parent_request_id))
        return []

    monkeypatch.setattr(par, "bound_reviewer_rows", _fake)
    return scans


def _replay_card() -> dict[str, Any]:
    return {
        "task_id": "T-1",
        "terminal_review": {"evidence": {"changed_path_hashes": {"a.py": "a" * 64}}},
    }


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason=(
        "AUDIT low src/aiworkhub/process_launcher_accept_review.py:853 "
        "accept_reviewer_rows scans the quality_review cards of the SAME "
        "predecessor request twice (carried_reviewer_evidence via reviewer_evidence "
        ":698, then replay_source_lens_packets :751): two full "
        "SELECT ... FROM tasks WHERE topic='quality_review' passes per accept_preview "
        "and per accept_review of an identical-bytes replay, where one read of the "
        "rows with both the sealed binding and the sealed packet is enough"
    ),
)
def test_predecessor_children_are_scanned_once_per_accept(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    scans = _scan_counter(monkeypatch)
    monkeypatch.setattr(review_orchestrator, "predecessor_link_request_id", lambda _c: "R-0")

    par.accept_reviewer_rows(_LedgerManager(tmp_path, {}), _replay_card(), "T-1", "R-1")

    assert scans.count("R-0") == 1


def test_scan_control_without_a_predecessor_reads_each_request_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    scans = _scan_counter(monkeypatch)
    monkeypatch.setattr(review_orchestrator, "predecessor_link_request_id", lambda _c: "")

    rows, packets = par.accept_reviewer_rows(
        _LedgerManager(tmp_path, {}), _replay_card(), "T-1", "R-1"
    )

    assert (rows, packets) == ([], {})
    assert scans == ["R-1"]


# --------------------------------------------------------------------------- #
# AUDIT 5 (low): a late-finalize walk-back reads the same request ledger twice
# --------------------------------------------------------------------------- #


def _bound_one_reviewer(monkeypatch: pytest.MonkeyPatch) -> None:
    def _fake(repo: Any, parent_task_id: str, parent_request_id: str, **_kw: Any) -> list[Any]:
        return [
            {
                "task_id": "QR-1",
                "lens": "correctness",
                "packet_sha256": "",
                "terminal_substatus": "review_ready",
                "receipt": None,
            }
        ]

    monkeypatch.setattr(par, "bound_reviewer_rows", _fake)


_REVIEW_READY = {"task_id": "QR-1", "state": "review_ready", "finished_at": "2026-09-08T01:00:00+00:00"}


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason=(
        "AUDIT low src/aiworkhub/process_launcher_accept_review.py:624 "
        "reviewer_evidence reads _request_events(rid) once to walk back a late "
        "finalize row (:536) and again for the overlay_unreachable probe of the "
        "same request: two ledger reads per such reviewer on every accept_preview "
        "and accept_review (via accept_reviewer_rows), where the first list is "
        "already in hand"
    ),
)
def test_walk_back_ledger_is_read_once_per_reviewer_request(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _bound_one_reviewer(monkeypatch)
    ledgers = {"rq-1": [dict(_REVIEW_READY), {"task_id": "QR-1", "state": "finalize_failed"}]}
    manager = _LedgerManager(tmp_path, ledgers)

    rows = par.reviewer_evidence(manager, "T-1", "R-1")

    assert [(row["request_id"], row["usable"]) for row in rows] == [("rq-1", True)]
    assert manager.event_reads == ["rq-1"]


def test_ledger_read_control_without_a_walk_back_reads_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _bound_one_reviewer(monkeypatch)
    ledgers = {"rq-1": [{"task_id": "QR-1", "state": "running"}, dict(_REVIEW_READY)]}
    manager = _LedgerManager(tmp_path, ledgers)

    rows = par.reviewer_evidence(manager, "T-1", "R-1")

    assert [(row["request_id"], row["usable"]) for row in rows] == [("rq-1", True)]
    assert manager.event_reads == ["rq-1"]


# --------------------------------------------------------------------------- #
# Passing tests for risky branches no other test pins
# --------------------------------------------------------------------------- #


def _card_with_sealed_tier(tier: str) -> dict[str, Any]:
    return {
        "task_id": "T-1",
        "terminal_review": {
            "evidence": {"quality_gate": {"review_risk_profile": {"effective_tier": tier}}}
        },
    }


def test_requested_tier_can_raise_but_never_lower_the_sealed_tier() -> None:
    ranks = quality_evidence._RISK_RANK
    top = max(ranks, key=ranks.__getitem__)
    bottom = min(ranks, key=ranks.__getitem__)
    card = _card_with_sealed_tier(top)

    assert par.effective_requested_risk_tier(card, bottom) == top
    assert par.effective_requested_risk_tier(card, None) == top
    assert par.effective_requested_risk_tier(_card_with_sealed_tier(bottom), top) == top


def test_unrecorded_tier_defaults_to_low_and_unknown_tier_is_passed_on_to_be_refused() -> None:
    assert par.server_derived_risk_tier({"task_id": "T-1"}) == ""
    assert par.effective_requested_risk_tier({"task_id": "T-1"}, None) == quality_evidence.RISK_LOW
    assert par.effective_requested_risk_tier({"task_id": "T-1"}, "nonsense") == "nonsense"


def test_a_sealed_profile_that_recorded_an_error_is_not_a_tier() -> None:
    card = _card_with_sealed_tier("high")
    card["terminal_review"]["evidence"]["quality_gate"]["review_risk_profile"]["error"] = "boom"

    assert par.server_derived_risk_tier(card) == ""
    assert par.review_ready_concurrency_evidence(card) is None


def test_manager_measured_digest_binds_exactly_the_stated_object() -> None:
    value = {"command": "pytest -q", "failing_output": "1 failed"}
    digest, reason = par.manager_measured_digest(value)
    canonical = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))

    assert reason == ""
    assert digest == hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    for bad in (
        {"command": "pytest -q"},
        {**value, "extra": "x"},
        {**value, "command": "  "},
        {**value, "failing_output": "x" * (par.MAX_MANAGER_MEASURED_OUTPUT_CHARS + 1)},
        {**value, "command": "\ud800"},
        "pytest",
    ):
        assert par.manager_measured_digest(bad) == ("", par.MANAGER_MEASURED_INVALID_ERROR)


def _evidence_id(relative: str, digest: str) -> str:
    return f"{par.MANAGER_EVIDENCE_ID_PREFIX}{relative}@{digest}"


def test_manager_evidence_is_verified_against_its_bytes_and_root(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    (repo / ".scratch").mkdir(parents=True)
    payload = b"red: neighbour test failed\n"
    (repo / ".scratch" / "run.txt").write_bytes(payload)
    (repo / "secret.txt").write_bytes(payload)
    digest = hashlib.sha256(payload).hexdigest()

    entry, error = par.manager_evidence_entry(repo, _evidence_id(".scratch/run.txt", digest))
    assert (entry, error) == ({"path": ".scratch/run.txt", "sha256": digest}, "")

    cases = {
        _evidence_id(".scratch/run.txt", "0" * 64): "manager_evidence_digest_mismatch",
        _evidence_id(".scratch/missing.txt", digest): "manager_evidence_missing",
        _evidence_id(".scratch/../secret.txt", digest): "manager_evidence_outside_root",
        _evidence_id("secret.txt", digest): "manager_evidence_outside_root",
        _evidence_id("/etc/passwd", digest): "manager_evidence_outside_root",
        _evidence_id(".scratch\\run.txt", digest): "manager_evidence_malformed",
        _evidence_id(".scratch/run.txt", digest.upper()): "manager_evidence_malformed",
    }
    for finding_id, expected in cases.items():
        assert par.manager_evidence_entry(repo, finding_id) == ({}, expected), finding_id


def test_failed_validation_rows_count_timeouts_and_nonzero_but_not_unrun() -> None:
    terminal = {
        "evidence": {
            "validation": [
                {"returncode": 0},
                {"returncode": 1},
                {"returncode": None, "timed_out": True},
                {"returncode": None},
                "not a row",
            ]
        }
    }

    assert par.failed_validation_rows(terminal) == frozenset({1, 2})
    assert par.failed_validation_rows({"evidence": {"validation": "x"}}) == frozenset()


def test_gate_only_failure_needs_every_declared_row_measurably_green() -> None:
    def terminal(rows: list[dict[str, Any]], gate: dict[str, Any]) -> dict[str, Any]:
        return {
            "substatus": "validation_failed",
            "evidence": {"validation": rows, "quality_gate": gate},
        }

    green = [{"returncode": 0}]
    assert par.quality_gate_only_failure(terminal(green, {"passed": False})) is True
    assert par.quality_gate_only_failure(terminal(green, {"passed": True})) is False
    assert par.quality_gate_only_failure(terminal([{"returncode": None}], {"passed": False})) is False
    assert par.quality_gate_only_failure(terminal([], {"passed": False})) is False
    assert (
        par.quality_gate_only_failure(
            {**terminal(green, {"passed": False}), "substatus": "review_ready"}
        )
        is False
    )


def test_sealed_correction_candidate_is_the_union_of_paths_and_hash_keys() -> None:
    evidence = {"changed_paths": ["b.py", "a.py"], "changed_path_hashes": {"c.py": "x", "a.py": "y"}}

    assert par.sealed_correction_candidate(evidence) == ["a.py", "b.py", "c.py"]
    assert par.sealed_correction_candidate({"changed_paths": "a.py"}) == []


def test_accept_marker_states_absent_present_and_unreadable(tmp_path: Path) -> None:
    marker = tmp_path / "marker.json"
    assert par._read_accept_marker(marker) == ("absent", {})

    marker.write_text(json.dumps({"pid": 4242}), encoding="utf-8")
    assert par._read_accept_marker(marker) == ("present", {"pid": 4242})

    for bad in (b"", b"{", b'{"pid": true}', b'{"pid": 0}', b"[1]"):
        marker.write_bytes(bad)
        assert par._read_accept_marker(marker) == ("unreadable", {}), bad


def test_blocker_error_string_is_kind_and_detail_capped() -> None:
    assert par._blocker("k")["error"] == "k"
    assert par._blocker("k", "d")["error"] == "k:d"
    assert len(par._blocker("k", "d" * 1000)["error"]) == 400
    assert len(par._blocker("k", "d" * 1000)["detail"]) == 300
