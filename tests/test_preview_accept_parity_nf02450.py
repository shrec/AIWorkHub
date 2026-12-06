"""NF-2026-02450: the packet keeps what a reviewer needs, and preview predicts accept.

Measured on GeoAI (0.13.20..0.13.26): an ADDED ``eval/*.json`` reached the
reviewer as a bare ``data_file_omitted`` row, ``accept_preview`` said
``blocked: false``, and ``accept_review`` then failed minutes later with
``quality_gate_failed:reviewer_could_not_inspect:correctness``.

Pinned here:

* every data-file row carries path, byte size and sha256, whether its content
  is kept or omitted, and an added data file small enough to read whole keeps
  its content -- in the shared packet AND in the per-lens packet a reviewer reads;
* the preview's reviewer verdict and the accept gate fold the SAME reviewer set:
  with ``reviewer_request_ids`` named, an unnamed bound could-not-inspect
  reviewer is excluded from both; without them it blocks both, identically.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from aiworkhub import process_launcher
from aiworkhub import process_launcher_accept_review as par
from aiworkhub import quality_evidence as qe
from aiworkhub import quality_reviewer
from aiworkhub import reviewer_hub_inspection

_PM = process_launcher.ProcessManager
EVAL_PATH = "eval/x.json"
BIG_PATH = "eval/big.json"
NAMED = "rq-correctness"
UNNAMED = "rq-unnamed-blind"


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _eval_json(rows: int) -> str:
    body = "".join(
        f'  "case_{index:05d}": {{"input": "q{index}", "expected": "a{index}"}},\n'
        for index in range(rows)
    )
    return "{\n" + body + '  "end": 0\n}\n'


def _packet(
    tmp_path: Path, candidate: dict[str, str], *, production_limits: bool = False
) -> tuple[dict, Path]:
    """The real producer over an empty baseline, then the real packet builder."""
    canonical = tmp_path / "canonical"
    worktree = tmp_path / "candidate"
    canonical.mkdir(parents=True, exist_ok=True)
    for rel, text in candidate.items():
        target = worktree / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(text.encode("utf-8"))
    hashes = {rel: _sha(text.encode("utf-8")) for rel, text in candidate.items()}
    manager = SimpleNamespace(
        repo=canonical,
        _QUALITY_REVIEW_SOURCE_TOTAL_MAX_BYTES=(
            _PM._QUALITY_REVIEW_SOURCE_TOTAL_MAX_BYTES
            if production_limits
            else 4 * 1024 * 1024
        ),
        _QUALITY_REVIEW_SOURCE_MAX_BYTES=(
            _PM._QUALITY_REVIEW_SOURCE_MAX_BYTES if production_limits else 1024 * 1024
        ),
        _QUALITY_REVIEW_SOURCE_CONTEXT_LINES=_PM._QUALITY_REVIEW_SOURCE_CONTEXT_LINES,
    )
    evidence = _PM._quality_review_source_evidence(
        manager, SimpleNamespace(path=worktree), hashes
    )
    packet = quality_reviewer.build_review_packet(
        request_id="req-nf02450",
        task_id="task-nf02450",
        claim_epoch=1,
        worker_provider="claude",
        changed_path_hashes=hashes,
        objective="Reviewer packet keeps every data file digest.",
        acceptance=["Preview predicts the accept verdict."],
        source_evidence=evidence,
    )
    return packet, worktree


def _rows(packet: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {row["path"]: row for row in packet["candidate"]["source_evidence"]}


def _both_packets(packet: dict) -> list[dict[str, dict[str, Any]]]:
    """The shared packet and the per-lens packet the reviewer actually reads."""
    lens_packet = quality_reviewer.build_lens_packet(packet, lens="correctness")
    return [_rows(packet), _rows(lens_packet)]


# ---------------------------------------------------------------------------
# (1) Packet rows.
# ---------------------------------------------------------------------------
def test_small_added_eval_json_keeps_size_sha256_and_content(tmp_path: Path) -> None:
    text = _eval_json(70)
    body = text.encode("utf-8")
    assert 3 * 1024 <= len(body) <= 5 * 1024  # the ~4 KB GeoAI fixture

    packet, _ = _packet(tmp_path, {EVAL_PATH: text})

    for rows in _both_packets(packet):
        row = rows[EVAL_PATH]
        assert row["path"] == EVAL_PATH
        assert row["source_bytes"] == len(body)
        assert row["candidate_sha256"] == _sha(body)
        assert "data_file_omitted" not in str(row.get("omission_reason") or "")
        assert row["diff_complete"] is True
        for line in text.splitlines():
            assert "+" + line + "\n" in row["excerpt"]


def test_added_data_file_over_the_data_bound_but_under_64kb_keeps_content(
    tmp_path: Path,
) -> None:
    text = _eval_json(500)
    body = text.encode("utf-8")
    assert len(body) <= quality_reviewer.MAX_ADDED_DATA_FILE_KEEP_BYTES
    assert len(body) > quality_reviewer.MAX_DATA_FILE_EXCERPT_CHARS

    packet, _ = _packet(tmp_path, {EVAL_PATH: text})

    for rows in _both_packets(packet):
        row = rows[EVAL_PATH]
        assert row["source_bytes"] == len(body)
        assert row["candidate_sha256"] == _sha(body)
        assert "omission_reason" not in row
        assert '+  "case_00499": {"input": "q499", "expected": "a499"},\n' in row["excerpt"]


def test_added_data_file_keeps_content_at_production_producer_limits(
    tmp_path: Path,
) -> None:
    # The GeoAI range under the real producer caps: over the 8 KB data bound
    # (so it used to be data_file_omitted) and within the producer's per-path
    # bound, so the whole file reaches the reviewer.
    text = _eval_json(280)
    body = text.encode("utf-8")
    assert len(body) > quality_reviewer.MAX_DATA_FILE_EXCERPT_CHARS
    assert len(body) < _PM._QUALITY_REVIEW_SOURCE_MAX_BYTES - 2 * 1024

    packet, _ = _packet(tmp_path, {EVAL_PATH: text}, production_limits=True)

    for rows in _both_packets(packet):
        row = rows[EVAL_PATH]
        assert row["source_bytes"] == len(body)
        assert row["candidate_sha256"] == _sha(body)
        assert "omission_reason" not in row
        assert row["diff_complete"] is True
        assert '+  "case_00279": {"input": "q279", "expected": "a279"},\n' in row["excerpt"]


def test_large_omitted_data_file_row_still_has_size_and_sha256(tmp_path: Path) -> None:
    text = _eval_json(2000)
    body = text.encode("utf-8")
    assert len(body) > quality_reviewer.MAX_ADDED_DATA_FILE_KEEP_BYTES

    packet, _ = _packet(tmp_path, {BIG_PATH: text, EVAL_PATH: _eval_json(70)})

    for rows in _both_packets(packet):
        row = rows[BIG_PATH]
        assert row["excerpt"] == ""
        assert row["omission_reason"].endswith("data_file_omitted")
        assert row["path"] == BIG_PATH
        assert row["source_bytes"] == len(body)
        assert row["candidate_sha256"] == _sha(body)
        # The small sibling still keeps its content beside it.
        assert rows[EVAL_PATH]["excerpt"]
    assert "case_01999" not in json.dumps(packet)


def test_deleted_large_data_file_ships_an_omitted_row_not_a_refusal() -> None:
    # A DELETED data file has no candidate digest (both sides are None).  Its
    # removal diff over the data bound, which no hunk reduction shrinks, must
    # still ship as a data_file_omitted row instead of refusing the packet.
    lines = [f'  "case_{index:05d}": {{"input": "q{index}"}},' for index in range(600)]
    excerpt = f"@@ -1,{len(lines)} +0,0 @@\n" + "".join(f"-{line}\n" for line in lines)
    excerpt_bytes = len(excerpt.encode("utf-8"))
    assert len(excerpt) > quality_reviewer.MAX_DATA_FILE_EXCERPT_CHARS
    evidence = {
        BIG_PATH: {
            "candidate_sha256": None,
            "excerpt": excerpt,
            "excerpt_bytes": excerpt_bytes,
            "source_bytes": 0,
            "truncated": False,
            "segments": [
                {
                    "kind": "delete",
                    "candidate_start_line": 0,
                    "candidate_end_line": 0,
                    "changed_start_line": 0,
                    "changed_end_line": 0,
                    "baseline_start_line": 1,
                    "baseline_end_line": len(lines),
                    "excerpt_bytes": excerpt_bytes,
                    "truncated": False,
                }
            ],
        }
    }

    packet = quality_reviewer.build_review_packet(
        request_id="req-nf02450",
        task_id="task-nf02450",
        claim_epoch=1,
        worker_provider="claude",
        changed_path_hashes={BIG_PATH: None},
        objective="Reviewer packet keeps every data file digest.",
        acceptance=["Preview predicts the accept verdict."],
        source_evidence=evidence,
    )

    row = _rows(packet)[BIG_PATH]
    assert row["excerpt"] == ""
    assert row["omission_reason"].endswith("data_file_omitted")
    assert row["candidate_sha256"] is None
    assert row["path"] == BIG_PATH


def test_kept_whole_data_file_never_refuses_a_later_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # eval/x.json sorts BEFORE src/z.py.  The code file's excerpt fits the
    # shared total alone and so does the whole data file, but not both: the
    # data file must fall back to its reduced row, never refuse the packet.
    code_path = "src/z.py"
    code = "".join(f"def f_{index}() -> int:\n    return {index}\n\n\n" for index in range(40))
    text = _eval_json(500)
    candidate = {EVAL_PATH: text, code_path: code}
    unbounded, _ = _packet(tmp_path / "unbounded", candidate)
    whole_len = len(_rows(unbounded)[EVAL_PATH]["excerpt"])
    code_len = len(_rows(unbounded)[code_path]["excerpt"])
    assert "omission_reason" not in _rows(unbounded)[EVAL_PATH]
    assert whole_len > quality_reviewer.MAX_DATA_FILE_EXCERPT_CHARS
    assert 0 < code_len <= quality_reviewer.MAX_SOURCE_EVIDENCE_CHARS
    monkeypatch.setattr(
        quality_reviewer, "MAX_SOURCE_EVIDENCE_TOTAL_CHARS", whole_len + code_len - 1
    )

    packet, _ = _packet(tmp_path / "bounded", candidate)

    rows = _rows(packet)
    body = text.encode("utf-8")
    data_row = rows[EVAL_PATH]
    assert data_row["omission_reason"].endswith("data_file_omitted")
    assert data_row["excerpt"] == ""
    assert data_row["diff_complete"] is False
    assert data_row["source_bytes"] == len(body)
    assert data_row["candidate_sha256"] == _sha(body)
    assert rows[code_path]["excerpt"] == _rows(unbounded)[code_path]["excerpt"]


# ---------------------------------------------------------------------------
# (2)/(3) Preview and accept fold the same reviewer set with the same rule.
# ---------------------------------------------------------------------------
def _report(lens: str, *, blind: bool) -> dict[str, Any]:
    findings = (
        [
            {
                "id": "pl-1",
                "severity": qe.SEVERITY_LOW,
                "disposition": qe.FINDING_DISPOSITION_PROCESS_LIMIT,
                "summary": "reviewer could not inspect the packet",
                "evidence": "eval/x.json was data_file_omitted",
            }
        ]
        if blind
        else []
    )
    return {
        "lens": lens,
        "provider": "reviewer-b",
        "read_only": True,
        "can_mutate_repo": False,
        "findings": findings,
    }


def _reviewer(request_id: str, lens: str, *, blind: bool) -> dict[str, Any]:
    """One bound reviewer row carrying the sealed receipt both folds read."""
    return {
        "task_id": f"QR_{request_id}",
        "lens": lens,
        "request_id": request_id,
        "state": "review_ready",
        "usable": True,
        "receipt": {"report": _report(lens, blind=blind)},
    }


def _bound_reviewers() -> list[dict[str, Any]]:
    # The unnamed blind reviewer is a DIFFERENT judgment lens, so the named
    # sighted correctness report cannot answer it when no ids are given.
    return [
        _reviewer(NAMED, qe.LENS_CORRECTNESS, blind=False),
        _reviewer(UNNAMED, qe.LENS_SECURITY, blind=True),
    ]


def _profile() -> dict[str, Any]:
    profile = qe.resolve_risk_profile(qe.RISK_MEDIUM)
    assert list(profile["required_reviewer_lenses"]) == [qe.LENS_CORRECTNESS]
    return profile


def _preview_fold(reviewers: list[dict], ids: list[str] | None) -> dict[str, Any]:
    """THE reviewer verdict accept_preview returns (and accept_review computes)."""
    return par.accept_reviewer_verdict(
        SimpleNamespace(repo=None),
        task_id="TARGET_TASK",
        request_id="target-req",
        reviewers=reviewers,
        reviewer_request_ids=ids,
        risk_profile=_profile(),
        terminal_substatus="review_ready",
    )


def _accept_gate(reviewers: list[dict], fold: dict[str, Any]) -> dict[str, Any]:
    """The accept gate over exactly the ids the accept verification loop reads."""
    by_id = {row["request_id"]: row for row in reviewers}
    reports = [
        reviewer_hub_inspection.stamp_report(
            by_id[request_id]["receipt"]["report"], request_id, False
        )
        for request_id in fold["reviewer_request_ids"]
    ]
    check = qe.EvidenceCheck(
        check_id="tests", kind="test", status=qe.STATUS_PASSED, summary=""
    )
    union = qe.EvidenceCheck(
        check_id="union", kind="test", status=qe.STATUS_PASSED, summary=""
    )
    return qe.fold_quality_verdict(
        [check],
        risk_profile=_profile(),
        reviewer_reports=reports,
        combined_tree_checks=[union],
        worker_provider="worker-a",
        human_approval=True,
    )


def _could_not_inspect(items: list[Any]) -> list[str]:
    return sorted(
        str(item)
        for item in items
        if str(item).startswith("reviewer_could_not_inspect:")
    )


def test_named_reviewer_clears_preview_and_accept_with_unnamed_blind_bound() -> None:
    reviewers = _bound_reviewers()

    fold = _preview_fold(reviewers, [NAMED])

    assert fold["blockers"] == []
    assert fold["reviewer_request_ids"] == [NAMED]
    assert fold["reviewer_request_id_source"] == "manager_named"
    unnamed = next(row for row in fold["per_lens"] if row["request_id"] == UNNAMED)
    assert unnamed["selected"] is False
    # The unnamed blind reviewer is not in the accept gate either.
    gate = _accept_gate(reviewers, fold)
    assert gate["passed"] is True
    assert _could_not_inspect(gate["blocking_evidence"]) == []


def test_without_ids_the_unnamed_blind_reviewer_blocks_preview_and_accept_alike() -> None:
    reviewers = _bound_reviewers()

    fold = _preview_fold(reviewers, None)

    assert sorted(fold["reviewer_request_ids"]) == sorted([NAMED, UNNAMED])
    preview_blind = _could_not_inspect([row["error"] for row in fold["blockers"]])
    assert preview_blind == [f"reviewer_could_not_inspect:{qe.LENS_SECURITY}"]
    gate = _accept_gate(reviewers, fold)
    assert gate["passed"] is False
    assert _could_not_inspect(gate["blocking_evidence"]) == preview_blind


def test_a_named_blind_reviewer_blocks_preview_and_accept_alike() -> None:
    # Naming ids never hides a blind reviewer the manager DID name.
    reviewers = _bound_reviewers()

    fold = _preview_fold(reviewers, [NAMED, UNNAMED])

    preview_blind = _could_not_inspect([row["error"] for row in fold["blockers"]])
    assert preview_blind == [f"reviewer_could_not_inspect:{qe.LENS_SECURITY}"]
    gate = _accept_gate(reviewers, fold)
    assert gate["passed"] is False
    assert _could_not_inspect(gate["blocking_evidence"]) == preview_blind
