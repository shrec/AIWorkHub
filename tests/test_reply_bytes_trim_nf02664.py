"""NF-2026-02664: two reply fields stop costing bytes the manager never uses.

* ``review_packet_section`` folds ``env_path`` of a PASSING host row to
  ``{entries, bytes, sha256}``; a failing row keeps the verbatim PATH and the
  stored ``result.json`` is untouched.
* The accept reply's ``needfix_candidates`` drops findings the manager already
  disposed or named in the accepted correction; undisposed findings stay.
"""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path

from aiworkhub import host_validation_stage as hvs
from aiworkhub import needfix_store
from aiworkhub.process_launcher_accept_review import drop_decided_needfix_candidates

REQUEST = "req_nf02664_trim"
TASK = "TASK_NF02664"
CARD = {"task_id": TASK, "host_commands": [["git", "diff", "--check"]]}
PATH_VALUE = os.pathsep.join(["/opt/a", "", "/opt/b", "/opt/c"])


def _store_result(tmp_path: Path, rows: list[dict]) -> Path:
    directory = hvs.stage_dir(tmp_path, REQUEST)
    directory.mkdir(parents=True)
    result_file = directory / hvs.RESULT_FILE
    result_file.write_text(
        json.dumps({"state": "passed", "host_commands": rows}), encoding="utf-8"
    )
    return result_file


def _row(**overrides) -> dict:
    row = {
        "argv": ["git", "diff"],
        "returncode": 0,
        "timed_out": False,
        "executable": "git",
        "env_path": PATH_VALUE,
    }
    row.update(overrides)
    return row


def test_a_passing_row_folds_env_path_and_leaves_result_json_unchanged(tmp_path):
    result_file = _store_result(tmp_path, [_row()])
    before = result_file.read_bytes()
    section = hvs.review_packet_section(tmp_path, REQUEST, CARD)
    assert section is not None
    (row,) = section["host_commands"]
    assert row["env_path"] == {
        "entries": 3,
        "bytes": len(PATH_VALUE),
        "sha256": hashlib.sha256(PATH_VALUE.encode("utf-8")).hexdigest(),
    }
    assert row["executable"] == "git" and row["returncode"] == 0
    assert result_file.read_bytes() == before


def test_a_failing_row_keeps_the_verbatim_env_path(tmp_path):
    failing = [
        _row(returncode=1),
        _row(returncode=None, spawn_error="FileNotFoundError"),
        _row(returncode=None, timed_out=True),
        _row(returncode=-9, stalled=True),
        _row(stalled=True),
    ]
    _store_result(tmp_path, failing)
    section = hvs.review_packet_section(tmp_path, REQUEST, CARD)
    assert section is not None
    assert [row["env_path"] for row in section["host_commands"]] == [PATH_VALUE] * len(failing)


def _draft() -> dict:
    findings = [
        {"id": f"F{n}", "disposition": "defect", "severity": "high", "summary": f"s{n}"}
        for n in (1, 2, 3, 4)
    ]
    card = {
        "task_id": TASK,
        "terminal_review": {
            "evidence": {
                "request_identity": {"request_id": REQUEST, "task_id": TASK},
                "changed_paths": ["src/x.py"],
                "quality_gate": {
                    "quality_verdict": {
                        "reviewer_reports": [{"lens": "correctness", "findings": findings}]
                    }
                },
            }
        },
    }
    return needfix_store.fold_draft_for_receipt(
        needfix_store.draft_from_review_evidence(card, request_id=REQUEST)
    )


def _kept_ids(draft) -> list[str]:
    return [candidate["finding_id"] for candidate in draft["candidates"]]


def _row_for(finding: str, disposition: str, actor: str) -> dict:
    return {
        "finding_id": f"reviewer:correctness:{finding}",
        "disposition": disposition,
        "actor": actor,
    }


def test_a_manager_disposed_finding_is_excluded():
    draft = _draft()
    assert _kept_ids(draft) == ["F1", "F2", "F3", "F4"]
    trimmed = drop_decided_needfix_candidates(
        draft,
        manager_dispositions=[
            _row_for("F1", "confirmed", "manager"),
            _row_for("F2", "dismissed", "manager"),
            _row_for("F3", "accepted_nonblocking", "system:accept"),
        ],
        corrected_finding_ids=(),
    )
    assert _kept_ids(trimmed) == ["F3", "F4"]
    assert trimmed["candidate_count"] == 2


def test_a_correction_named_finding_is_excluded():
    trimmed = drop_decided_needfix_candidates(
        _draft(),
        manager_dispositions=[],
        corrected_finding_ids=["reviewer:correctness:F4", "validation:0"],
    )
    assert _kept_ids(trimmed) == ["F1", "F2", "F3"]


def test_undisposed_findings_are_kept_exactly_as_before():
    draft = _draft()
    assert drop_decided_needfix_candidates(
        draft, manager_dispositions=[], corrected_finding_ids=()
    ) == draft
    assert drop_decided_needfix_candidates(
        draft,
        manager_dispositions=[_row_for("F9", "confirmed", "manager")],
        corrected_finding_ids=["reviewer:correctness:F8"],
    ) == draft
    assert drop_decided_needfix_candidates(
        "not-a-draft", manager_dispositions=None, corrected_finding_ids=None
    ) == "not-a-draft"
