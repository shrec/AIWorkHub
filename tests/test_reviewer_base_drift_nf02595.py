"""NF-2026-02595: the reviewer diff is against the candidate's recorded base.

Canonical moving past the base a candidate was launched from (another accept
adding ``def x()``) must not show up as a candidate deletion.  The drift is
reported only as the ``base_drift`` label, a real deletion keeps recorded-base
line numbers, and an unverifiable recorded base fails closed to an empty,
named baseline -- canonical bytes never stand in for a drifted base.
"""

from __future__ import annotations

import hashlib
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from aiworkhub import (
    process_launcher_source_evidence,
    promotion_merge,
    quality_review_scope,
    quality_reviewer,
    worker_workspace,
)
from aiworkhub.quality_reviewer import ReviewerEvidenceError

PATH = "src/module.py"

BASE = (
    b"def a():\n"
    b"    return 1\n"
    b"\n"
    b"\n"
    b"def b():\n"
    b"    guard = True\n"
    b"    return 2\n"
)
# One small edit (base line 2) and one deleted base line (base line 6).
CANDIDATE = (
    b"def a():\n"
    b"    return 10\n"
    b"\n"
    b"\n"
    b"def b():\n"
    b"    return 2\n"
)
X_FUNC = b"def x():\n    return 'x'\n"
APPENDED = BASE + b"\n\n" + X_FUNC  # x() at canonical lines 10-11
PREPENDED = X_FUNC + b"\n\n" + BASE  # x() at canonical lines 1-2


def _git(repo: Path, *args: str, data: bytes | None = None) -> bytes:
    result = subprocess.run(
        ["git", *args], cwd=repo, input=data, capture_output=True, timeout=60
    )
    assert result.returncode == 0, (args, result.stderr.decode("utf-8", "replace"))
    return result.stdout


def _setup(
    tmp_path: Path, canonical_after: bytes, *, record_blobs: bool = True
) -> tuple[Path, SimpleNamespace, str]:
    """Canonical at BASE (recorded), then moved to ``canonical_after``.

    ``record_blobs=False`` skips Git entirely for cases whose outcome never
    consults a recorded blob (undrifted paths, absent or malformed OIDs).
    """
    canonical = tmp_path / "canonical"
    candidate = tmp_path / "candidate"
    (canonical / "src").mkdir(parents=True)
    (candidate / "src").mkdir(parents=True)
    (canonical / PATH).write_bytes(BASE)
    parent_baseline = {PATH: worker_workspace._hash_path(canonical / PATH)}
    blobs: dict[str, str] = {}
    if record_blobs:
        _git(canonical, "init", "-q")
        blobs = promotion_merge.record_base_blobs(canonical, parent_baseline)
        assert set(blobs) == {PATH}
    (canonical / PATH).write_bytes(canonical_after)
    (candidate / PATH).write_bytes(CANDIDATE)
    workspace = SimpleNamespace(
        path=candidate, parent_baseline=parent_baseline, parent_baseline_blob=blobs
    )
    return canonical, workspace, hashlib.sha256(CANDIDATE).hexdigest()


def _manager(repo: Path) -> SimpleNamespace:
    return SimpleNamespace(
        repo=repo,
        _QUALITY_REVIEW_SOURCE_TOTAL_MAX_BYTES=64 * 1024,
        _QUALITY_REVIEW_SOURCE_MAX_BYTES=24 * 1024,
        _QUALITY_REVIEW_SOURCE_CONTEXT_LINES=3,
    )


def _evidence(repo: Path, workspace: object, digest: str) -> dict:
    return process_launcher_source_evidence.quality_review_source_evidence(
        _manager(repo), workspace, {PATH: digest}
    )


def _packet_row(evidence: dict, digest: str) -> dict:
    packet = quality_reviewer.build_review_packet(
        request_id="target-request-1",
        task_id="TARGET_TASK_1",
        claim_epoch=1,
        worker_provider="codex_cli",
        changed_path_hashes={PATH: digest},
        source_evidence=evidence,
    )
    return packet["candidate"]["source_evidence"][0]


def _findings_packet(*, segments: list[dict]) -> dict:
    # Local copy of the tests/test_fix_batch_11_nf00794.py packet shape.
    scoped = {
        lens: {"known_unknowns": [], "packet": {"changed_paths": [{"path": PATH}]}}
        for lens in ("correctness", "security", "code_quality")
    }
    return {
        "candidate": {
            "changed_paths": [{"path": PATH, "sha256": "a" * 64}],
            "source_evidence": [{"path": PATH, "segments": list(segments)}],
            "scoped_audits": scoped,
        },
        "mechanical_checks": [],
    }


def _baseline_finding(line_start: int, line_end: int) -> dict:
    return {
        "severity": "high",
        "summary": "Deleted function breaks callers",
        "evidence": "the removed lines were the only definition",
        "evidence_reference": {
            "kind": "baseline",
            "path": PATH,
            "line_start": line_start,
            "line_end": line_end,
        },
    }


def _removed_lines(excerpt: str) -> list[str]:
    return [line for line in excerpt.splitlines() if line.startswith("-")]


def _baseline_spans(segments: list[dict]) -> list[tuple[str, int, int]]:
    return [
        (s["kind"], s["baseline_start_line"], s["baseline_end_line"])
        for s in segments
        if s["kind"] in {"delete", "replace"}
    ]


@pytest.mark.parametrize(
    ("canonical_after", "x_lines"),
    [(APPENDED, (10, 11)), (PREPENDED, (1, 2))],
    ids=["appended", "prepended"],
)
def test_canonical_drift_is_a_label_not_a_candidate_deletion(
    tmp_path: Path, canonical_after: bytes, x_lines: tuple[int, int]
) -> None:
    canonical, workspace, digest = _setup(tmp_path, canonical_after)

    row = _evidence(canonical, workspace, digest)[PATH]

    assert row["base_drift"] is True
    assert "baseline_omission_reason" not in row
    assert row["diff_complete"] is True
    assert "def x" not in row["excerpt"]
    # Only the candidate's own removals, at RECORDED-base line numbers: the
    # prepended drift would put the deleted guard at canonical line 10.
    assert _removed_lines(row["excerpt"]) == ["-    return 1", "-    guard = True"]
    assert _baseline_spans(row["segments"]) == [("replace", 2, 2), ("delete", 6, 6)]
    base_line_count = BASE.count(b"\n")
    assert all(s["baseline_end_line"] <= base_line_count for s in row["segments"])

    packet_row = _packet_row({PATH: row}, digest)
    assert packet_row["base_drift"] is True
    assert _baseline_spans(packet_row["segments"]) == [("replace", 2, 2), ("delete", 6, 6)]

    findings_packet = _findings_packet(segments=packet_row["segments"])
    # A blocking finding citing only x()'s canonical lines is unbound.
    with pytest.raises(ReviewerEvidenceError, match="review_finding_0_baseline_reference_unbound"):
        quality_reviewer.normalize_packet_findings(
            findings_packet, lens="correctness", findings=[_baseline_finding(*x_lines)]
        )
    # The real deletion stays citable at its recorded-base line.
    accepted = quality_reviewer.normalize_packet_findings(
        findings_packet, lens="correctness", findings=[_baseline_finding(6, 6)]
    )
    assert accepted[0]["evidence_reference"] == {
        "kind": "baseline",
        "path": PATH,
        "line_start": 6,
        "line_end": 6,
    }


def test_undrifted_path_and_missing_parent_baseline_are_unchanged(tmp_path: Path) -> None:
    canonical, workspace, digest = _setup(tmp_path, BASE, record_blobs=False)
    legacy = _evidence(canonical, SimpleNamespace(path=workspace.path), digest)
    empty = _evidence(
        canonical, SimpleNamespace(path=workspace.path, parent_baseline={}), digest
    )
    recorded = _evidence(canonical, workspace, digest)

    assert recorded == legacy == empty
    assert "base_drift" not in recorded[PATH]
    assert "base_drift" not in _packet_row(recorded, digest)


def _unrelated_oid(repo: Path) -> str:
    return _git(repo, "hash-object", "-w", "--stdin", data=b"other\n").decode().strip()


@pytest.mark.parametrize("blob", ["missing", "malformed", "absent_object", "wrong_digest"])
def test_unverifiable_recorded_base_fails_closed_to_empty_baseline(
    tmp_path: Path, blob: str
) -> None:
    # Only a well-formed OID reaches ``git cat-file``; the rest never touch Git.
    real_repo = blob in {"absent_object", "wrong_digest"}
    canonical, workspace, digest = _setup(tmp_path, APPENDED, record_blobs=real_repo)
    oids = {
        "missing": None,
        "malformed": "zz",
        "absent_object": "0" * 40,
        "wrong_digest": _unrelated_oid(canonical) if blob == "wrong_digest" else None,
    }
    workspace.parent_baseline_blob = {} if oids[blob] is None else {PATH: oids[blob]}

    row = _evidence(canonical, workspace, digest)[PATH]

    assert row["base_drift"] is True
    assert row["baseline_omission_reason"] == "recorded_base_unavailable"
    # Canonical bytes are never used: nothing is "removed" and x() is absent.
    assert _removed_lines(row["excerpt"]) == []
    assert "def x" not in row["excerpt"]
    assert {s["kind"] for s in row["segments"]} == {"insert"}

    packet_row = _packet_row({PATH: row}, digest)
    assert packet_row["base_drift"] is True
    assert packet_row["baseline_omission_reason"] == "recorded_base_unavailable"


def test_path_absent_at_base_is_all_candidate(tmp_path: Path) -> None:
    canonical, workspace, _ = _setup(tmp_path, BASE, record_blobs=False)
    new_path = "src/new.py"
    new_bytes = b"def fresh():\n    return 0\n"
    (workspace.path / new_path).write_bytes(new_bytes)
    workspace.parent_baseline = {**workspace.parent_baseline, new_path: None}
    digest = hashlib.sha256(new_bytes).hexdigest()

    def new_row() -> dict:
        return process_launcher_source_evidence.quality_review_source_evidence(
            _manager(canonical), workspace, {new_path: digest}
        )[new_path]

    untouched = new_row()
    assert "base_drift" not in untouched
    assert _removed_lines(untouched["excerpt"]) == []

    # Another accept created the same path in canonical after the base.
    (canonical / new_path).write_bytes(b"def other():\n    return 1\n")
    drifted = new_row()
    assert drifted["base_drift"] is True
    assert "baseline_omission_reason" not in drifted
    assert _removed_lines(drifted["excerpt"]) == []
    assert drifted["excerpt"] == untouched["excerpt"]


def test_semantic_projection_falls_back_for_a_drifted_row(tmp_path: Path) -> None:
    row = {"diff_complete": True, "truncated": False, "segments": [], "base_drift": True}
    with pytest.raises(quality_review_scope._ProjectionFallback):
        quality_review_scope._project_path(
            path=PATH,
            digest="a" * 64,
            row=row,
            authority_repo=tmp_path,
            candidate_repo=tmp_path,
            graph=None,
        )
