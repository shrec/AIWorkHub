"""NF-2026-03081: a path the candidate deleted is reviewed as a deletion.

The reviewer prompt used to list a deleted path (sealed sha256 null, source
evidence row cut by the producer) among the paths that "cannot be read through
the overlay" and order them escalated as process_limit.  Both reviewers obeyed
and the gate marked the lenses could_not_inspect.  The prompt now names the
deletion in its own block and never as a process_limit; a path with a null or
mismatching digest that is NOT a proven deletion stays escalated.
"""

from __future__ import annotations

import hashlib
import json

from aiworkhub import quality_reviewer

LENSES = ("correctness", "security", "code_quality")
READ = "src/aiworkhub/kept_module.py"
GONE = "src/aiworkhub/removed_module.py"
GONE_TWO = "src/aiworkhub/removed_other.py"
BAD = "src/aiworkhub/bad_digest.py"
DELETED_BLOCK = "DELETED PATHS. The candidate deleted these paths"
ESCALATE = "Escalate them as process_limit findings."
UNREADABLE = "cannot be read through the overlay"
DEFAULT_CLAUSE = (
    "Fail closed on unknowns: a non-empty known_unknowns list, or missing or "
    "stale changed-segment evidence for any changed path, must be escalated as "
    "a process_limit finding and can never support a clean result.\n"
)


def _digest(path: str) -> str:
    return hashlib.sha256(f"candidate bytes of {path}".encode("utf-8")).hexdigest()


def _segments(count: int) -> list[dict]:
    return [
        {
            "kind": "replace",
            "candidate_start_line": 10 * index + 1,
            "candidate_end_line": 10 * index + 4,
            "changed_start_line": 10 * index + 1,
            "changed_end_line": 10 * index + 4,
            "baseline_start_line": 10 * index + 1,
            "baseline_end_line": 10 * index + 4,
            "excerpt_bytes": 40,
            "truncated": index > 0,
        }
        for index in range(count)
    ]


def _cut_row(digest: str | None) -> dict:
    excerpt = "@@ replace @@\n+kept\n"
    return {
        "candidate_sha256": digest,
        "excerpt": excerpt,
        "excerpt_bytes": len(excerpt),
        "source_bytes": 8192,
        "truncated": True,
        "diff_complete": False,
        "segments": _segments(2),
        "omission_reason": "changed_hunks_omitted:1",
    }


def _deleted_row() -> dict:
    return {
        "candidate_sha256": None,
        "excerpt": "",
        "excerpt_bytes": 0,
        "source_bytes": 0,
        "truncated": False,
        "diff_complete": False,
        "segments": [],
        "omission_reason": "candidate_deleted_or_non_file",
    }


def _scoped_audit(lens: str, paths: list[str]) -> dict:
    inner = {
        "task_id": "T-NF3081",
        "review_lens": {"lens_kind": lens},
        "changed_paths": [{"path": path} for path in paths],
        "known_unknowns": [],
    }
    digest = hashlib.sha256(
        json.dumps(
            inner, ensure_ascii=False, separators=(",", ":"), sort_keys=True
        ).encode("utf-8")
    ).hexdigest()
    return {
        "schema_id": "aiworkhub.scoped_audit.v1",
        "fingerprint": digest,
        "known_unknowns": [],
        "packet": inner,
    }


def _packet(rows: dict[str, tuple[str | None, dict]]) -> dict:
    """``rows``: path -> (sealed sha256, source_evidence row)."""

    paths = sorted(rows)
    packet = quality_reviewer.build_review_packet(
        request_id="R-NF3081",
        task_id="T-NF3081",
        claim_epoch=1,
        worker_provider="codex_cli",
        changed_path_hashes={path: rows[path][0] for path in paths},
        source_evidence={path: rows[path][1] for path in paths},
        scoped_audits={lens: _scoped_audit(lens, paths) for lens in LENSES},
    )
    return quality_reviewer.build_lens_packet(packet, lens="correctness")


def _resealed(packet: dict) -> dict:
    body = {key: value for key, value in packet.items() if key != "packet_sha256"}
    encoded = json.dumps(
        body, ensure_ascii=False, separators=(",", ":"), sort_keys=True
    ).encode("utf-8")
    return {**body, "packet_sha256": hashlib.sha256(encoded).hexdigest()}


def _prompt(packet: dict) -> str:
    return quality_reviewer.build_review_prompt(packet, lens="correctness")


def _escalation_lines(prompt: str) -> list[str]:
    return [line for line in prompt.splitlines() if UNREADABLE in line]


def test_deleted_path_beside_a_readable_one_is_a_deletion_not_a_process_limit() -> None:
    packet = _packet(
        {
            READ: (_digest(READ), _cut_row(_digest(READ))),
            GONE: (None, _deleted_row()),
        }
    )

    coverage = quality_reviewer.candidate_hunk_inspection_coverage(packet)
    prompt = _prompt(packet)

    assert coverage["complete"] is True and coverage["unreachable"] == []
    gone_row = next(row for row in coverage["paths"] if row["path"] == GONE)
    assert gone_row["deleted"] is True
    assert gone_row["inline"] is False and gone_row["overlay_reachable"] is False
    assert "deleted" not in next(row for row in coverage["paths"] if row["path"] == READ)
    start = prompt.index(DELETED_BLOCK)
    block = prompt[start : prompt.index("\n", start)]
    assert json.dumps(GONE) in block
    assert "bodygrep" in block and "sha256 null" in block
    assert "never a process_limit finding" in block
    assert READ not in block
    assert UNREADABLE not in prompt and ESCALATE not in prompt
    assert "OMITTED CHANGED HUNKS." in prompt


def test_deletion_only_packet_still_prints_the_deletion_block() -> None:
    packet = _packet({GONE: (None, _deleted_row()), GONE_TWO: (None, _deleted_row())})

    coverage = quality_reviewer.candidate_hunk_inspection_coverage(packet)
    prompt = _prompt(packet)

    assert coverage["complete"] is True and coverage["unreachable"] == []
    assert DELETED_BLOCK in prompt
    assert json.dumps(GONE) in prompt and json.dumps(GONE_TWO) in prompt
    assert "OMITTED CHANGED HUNKS." not in prompt
    assert ESCALATE not in prompt
    assert DEFAULT_CLAUSE not in prompt
    assert "for any changed path that was not deleted" in prompt


def test_fail_closed_sentence_excludes_deleted_paths_only_when_there_are_any() -> None:
    with_deletion = _prompt(
        _packet(
            {
                READ: (_digest(READ), _cut_row(_digest(READ))),
                GONE: (None, _deleted_row()),
            }
        )
    )
    without = _prompt(_packet({READ: (_digest(READ), _cut_row(_digest(READ)))}))

    assert "that was not deleted and is still missing or stale" in with_deletion
    assert "not deleted" not in without
    assert DELETED_BLOCK not in without
    assert "OMITTED CHANGED HUNKS." in without


def test_packet_without_a_deletion_keeps_the_ordinary_prompt() -> None:
    packet = _packet({READ: (_digest(READ), _cut_row(_digest(READ)))})
    inline = dict(_cut_row(_digest(READ)), diff_complete=True, truncated=False)
    inline.pop("omission_reason")
    inline["segments"] = []

    assert DELETED_BLOCK not in _prompt(packet)
    assert quality_reviewer._omitted_hunk_overlay_instruction(
        packet, packet_digest=packet["packet_sha256"]
    ).startswith("OMITTED CHANGED HUNKS.")
    inline_packet = _packet({READ: (_digest(READ), inline)})
    assert (
        quality_reviewer._omitted_hunk_overlay_instruction(
            inline_packet, packet_digest=inline_packet["packet_sha256"]
        )
        == ""
    )
    assert DEFAULT_CLAUSE in _prompt(inline_packet)


def test_null_digest_that_is_not_a_proven_deletion_stays_escalated() -> None:
    # Sealed sha256 null, but the row is a cut excerpt, not the producer's
    # deletion record: nothing proves the path was deleted.
    packet = _packet(
        {
            READ: (_digest(READ), _cut_row(_digest(READ))),
            GONE: (None, _cut_row(None)),
        }
    )

    coverage = quality_reviewer.candidate_hunk_inspection_coverage(packet)
    prompt = _prompt(packet)

    assert coverage["unreachable"] == [GONE]
    assert "deleted" not in next(row for row in coverage["paths"] if row["path"] == GONE)
    (line,) = _escalation_lines(prompt)
    assert json.dumps(GONE) in line and ESCALATE in line
    assert DELETED_BLOCK not in prompt


def test_mismatching_digest_stays_escalated_beside_a_deletion() -> None:
    packet = _packet(
        {
            READ: (_digest(READ), _cut_row(_digest(READ))),
            BAD: (_digest(BAD), _cut_row(_digest(BAD))),
            GONE: (None, _deleted_row()),
        }
    )
    for row in packet["candidate"]["source_evidence"]:
        if row["path"] == BAD:
            row["candidate_sha256"] = "f" * 64
    packet = _resealed(packet)

    coverage = quality_reviewer.candidate_hunk_inspection_coverage(packet)
    prompt = _prompt(packet)

    assert coverage["unreachable"] == [BAD] and coverage["complete"] is False
    (line,) = _escalation_lines(prompt)
    assert json.dumps(BAD) in line and ESCALATE in line
    assert GONE not in line
    assert DELETED_BLOCK in prompt and json.dumps(GONE) in prompt


def test_sealed_digest_with_a_deletion_shaped_row_is_not_a_deletion() -> None:
    packet = _packet({GONE: (None, _deleted_row())})
    for row in packet["candidate"]["changed_paths"]:
        row["sha256"] = _digest(GONE)
    packet = _resealed(packet)

    coverage = quality_reviewer.candidate_hunk_inspection_coverage(packet)

    assert coverage["unreachable"] == [GONE]
    assert DELETED_BLOCK not in _prompt(packet)


def test_deletion_block_names_a_bounded_number_of_paths() -> None:
    total = quality_reviewer.MAX_OVERLAY_INSTRUCTION_PATHS + 3
    names = [f"src/aiworkhub/gone_{index:02d}.py" for index in range(total)]
    packet = _packet({name: (None, _deleted_row()) for name in names})

    prompt = _prompt(packet)
    start = prompt.index(DELETED_BLOCK)
    block = prompt[start : prompt.index("\n", start)]

    assert block.count("src/aiworkhub/gone_") == (
        quality_reviewer.MAX_OVERLAY_INSTRUCTION_PATHS
    )
    assert " and 3 more." in block
