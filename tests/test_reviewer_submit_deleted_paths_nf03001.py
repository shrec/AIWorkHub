"""NF-2026-03001: a candidate that moves files (``git mv``) is submittable.

The packet's ``candidate.changed_paths`` carries ``sha256: null`` for the DELETED
old path.  Before the fix ``_inspected_file_rows`` demanded every row be
``{path, <str hash>}`` naming a hashed path, so a reviewer that listed the
deleted path exactly as the packet shows it was refused
(``quality_review_inspected_files_<i>_shape_invalid`` for the null hash, and
``..._not_a_changed_path`` for any hash it invented).  The deleted path may now
be named with ``sha256: null`` (never required), only when the packet lists it
as deleted, and the fold agrees with the submit check.
"""

from __future__ import annotations

from aiworkhub import quality_evidence, reviewer_hub_inspection
from aiworkhub import worker_ai_tools_mcp as mcp

OLD, NEW, OTHER = "src/old_name.py", "src/new_name.py", "src/other.py"
NEW_HASH = "a" * 64
OTHER_HASH = "b" * 64
PACKET = {
    "candidate": {
        "changed_paths": [
            {"path": NEW, "sha256": NEW_HASH},
            {"path": OLD, "sha256": None},
            {"path": OTHER, "sha256": OTHER_HASH},
        ]
    }
}
HASHES = reviewer_hub_inspection.packet_changed_path_hashes(PACKET)
NEW_ROW = {"path": NEW, "sha256": NEW_HASH}
OTHER_ROW = {"path": OTHER, "sha256": OTHER_HASH}
OLD_ROW = {"path": OLD, "sha256": None}


def test_packet_reader_names_the_deleted_path_only() -> None:
    assert reviewer_hub_inspection.packet_deleted_paths(PACKET) == {OLD}
    assert OLD not in HASHES
    assert reviewer_hub_inspection.packet_deleted_paths({}) == frozenset()


def test_deleted_path_bound_as_deleted_is_accepted_and_stored() -> None:
    rows, reason = mcp._inspected_file_rows(PACKET, [OLD_ROW, OTHER_ROW, NEW_ROW])
    assert reason == ""
    assert rows == sorted([NEW_ROW, OLD_ROW, OTHER_ROW], key=lambda row: row["path"])
    assert {"path": OLD, "sha256": None} in rows


def test_omitting_the_deleted_path_is_accepted_and_not_missing() -> None:
    rows, reason = mcp._inspected_file_rows(PACKET, [NEW_ROW, OTHER_ROW])
    assert reason == ""
    assert OLD not in {row["path"] for row in rows}
    report = {"findings": [], "inspected_files": rows}
    assert quality_evidence.reviewer_report_missing_paths(report, HASHES) == ()
    assert quality_evidence.inspected_report_hashes_bound(report, HASHES)


def test_fold_agrees_with_submit_for_the_deleted_marker() -> None:
    rows, _ = mcp._inspected_file_rows(PACKET, [OLD_ROW, OTHER_ROW, NEW_ROW])
    report = {"findings": [], "inspected_files": rows}
    assert quality_evidence.inspected_hashes_match_candidate(report, HASHES)
    assert quality_evidence.reviewer_report_missing_paths(report, HASHES) == ()
    assert quality_evidence.inspected_report_hashes_bound(report, HASHES)


def test_fold_still_reports_a_missing_hashed_path_beside_the_marker() -> None:
    report = {"findings": [], "inspected_files": [OLD_ROW, NEW_ROW]}
    assert quality_evidence.reviewer_report_missing_paths(report, HASHES) == (OTHER,)
    assert not quality_evidence.inspected_report_hashes_bound(report, HASHES)


def test_marker_alone_binds_nothing() -> None:
    report = {"findings": [], "inspected_files": [OLD_ROW]}
    assert not quality_evidence.inspected_hashes_match_candidate(report, HASHES)


def test_null_hash_on_a_hashed_path_is_unbound_in_the_fold() -> None:
    report = {
        "findings": [],
        "inspected_files": [{"path": NEW, "sha256": None}, OTHER_ROW],
    }
    assert not quality_evidence.inspected_hashes_match_candidate(report, HASHES)
    assert not quality_evidence.inspected_report_hashes_bound(report, HASHES)


def test_card_sealed_deletion_is_not_a_missing_path() -> None:
    """NF-2026-03032: the card seals a deleted path as None, the packet omits it."""

    sealed = {**HASHES, OLD: None}
    for rows in ([NEW_ROW, OTHER_ROW], [OLD_ROW, NEW_ROW, OTHER_ROW]):
        report = {"lens": "correctness", "findings": [], "inspected_files": rows}
        assert quality_evidence.reviewer_report_missing_paths(report, sealed) == ()
        assert quality_evidence.blind_lens_missing_paths([report], sealed) == {}
        assert quality_evidence.inspected_report_hashes_bound(report, sealed)
    partial = {"findings": [], "inspected_files": [OLD_ROW, NEW_ROW]}
    assert quality_evidence.reviewer_report_missing_paths(partial, sealed) == (OTHER,)


def test_deletion_claim_for_a_hashed_path_is_refused_naming_the_index() -> None:
    rows, reason = mcp._inspected_file_rows(
        PACKET, [OLD_ROW, {"path": NEW, "sha256": None}]
    )
    assert rows == []
    assert reason == "quality_review_inspected_files_1_not_a_deleted_path"


def test_deletion_claim_for_a_path_outside_the_packet_is_refused() -> None:
    rows, reason = mcp._inspected_file_rows(
        PACKET, [{"path": "src/unknown.py", "sha256": None}]
    )
    assert rows == []
    assert reason == "quality_review_inspected_files_0_not_a_deleted_path"


def test_wrong_hash_on_an_existing_path_is_still_a_mismatch() -> None:
    rows, reason = mcp._inspected_file_rows(
        PACKET, [OLD_ROW, {"path": NEW, "sha256": "d" * 64}, OTHER_ROW]
    )
    assert rows == []
    assert reason == "quality_review_inspected_files_1_sha256_mismatch"


def test_a_hash_for_the_deleted_path_is_not_a_changed_path() -> None:
    rows, reason = mcp._inspected_file_rows(PACKET, [{"path": OLD, "sha256": "c" * 64}])
    assert rows == []
    assert reason == "quality_review_inspected_files_0_not_a_changed_path"


def test_row_without_a_sha256_key_is_still_shape_invalid() -> None:
    rows, reason = mcp._inspected_file_rows(PACKET, [{"path": OLD}])
    assert rows == []
    assert reason == "quality_review_inspected_files_0_shape_invalid"


def test_marker_only_list_still_names_the_missing_hashed_paths() -> None:
    rows, reason = mcp._inspected_file_rows(PACKET, [OLD_ROW])
    assert rows == []
    assert reason == f"quality_review_inspected_files_missing:{NEW},{OTHER}"
