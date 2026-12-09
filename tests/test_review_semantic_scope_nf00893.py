"""NF-2026-00893: the review packet projects joined semantic edits to their symbols.

A changed path whose authenticated semantic-edit receipts join the candidate
bytes is shown to reviewers as its edited ranges expanded to their enclosing
symbols (plus impacted callers/tests when the graph has them) and records
``review_scope=semantic_projection``.  Every fallback keeps the exact evidence
produced today, the very same row, and records ``review_scope=full_file`` with
a named reason -- one test per fallback.
"""

from __future__ import annotations

import hashlib
import sqlite3
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from aiworkhub import quality_review_scope, quality_reviewer
from aiworkhub.process_launcher import ProcessManager
from aiworkhub.process_launcher_source_evidence import quality_review_source_evidence
from aiworkhub.semantic_edit_evidence import (
    semantic_edit_path_identifier,
    semantic_edit_review_joins,
)


PATH = "pkg/module.py"
NAMES = ("alpha", "beta", "gamma", "delta", "epsilon")
LENSES = ("code_quality", "correctness", "security")
# Each fixture function is 14 lines: def, 10 steps, return, two blanks.
GAMMA_START = 3 + 14 * NAMES.index("gamma")
GAMMA_END = GAMMA_START + 11


def _module(edits: dict[tuple[str, int], str] | None = None) -> bytes:
    edits = edits or {}
    parts = ['"""Fixture module."""\n', "\n"]
    for name in NAMES:
        parts.append(f"def {name}(value):\n")
        for step in range(10):
            default = f"    value = value + {step}  # {name} step {step}\n"
            parts.append(edits.get((name, step), default))
        parts.append("    return value\n\n\n")
    return "".join(parts).encode("utf-8")


OLD_LINE = "    value = value + 4  # gamma step 4\n"
NEW_LINE = "    value = value * 4  # gamma step 4\n"
BASELINE = _module()
CANDIDATE = _module({("gamma", 4): NEW_LINE})


@pytest.fixture(autouse=True)
def _no_canonical_graph(monkeypatch: pytest.MonkeyPatch) -> None:
    """Deterministic: no test reads the host's canonical Source Graph."""
    monkeypatch.setattr(quality_review_scope, "_graph_connection", lambda repo: None)


def _write(root: Path, relative: str, data: bytes | None) -> None:
    root.mkdir(parents=True, exist_ok=True)
    if data is None:
        return
    target = root / relative
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(data)


def _receipt(
    path: str, *, file_bytes: int, old_region_bytes: int, replacement_bytes: int
) -> dict[str, Any]:
    return {
        "path_sha256": semantic_edit_path_identifier(path),
        "file_bytes": file_bytes,
        "range_count": 1,
        "old_region_bytes": old_region_bytes,
        "replacement_bytes": replacement_bytes,
        "model_reemitted_old_bytes": 0,
        "token_savings_claimed": False,
    }


def _small_edit_receipt() -> dict[str, Any]:
    return _receipt(
        PATH,
        file_bytes=len(BASELINE),
        old_region_bytes=len(OLD_LINE.encode("utf-8")),
        replacement_bytes=len(NEW_LINE.encode("utf-8")),
    )


def _whole_receipt(before: bytes, after: bytes) -> dict[str, Any]:
    return _receipt(
        PATH,
        file_bytes=len(before),
        old_region_bytes=len(before),
        replacement_bytes=len(after),
    )


def _gate(
    *receipts: dict[str, Any], declarations: tuple[dict[str, Any], ...] = ()
) -> dict[str, Any]:
    return {
        "verification": {
            "ok": True,
            "semantic_edit_apply_receipts": list(receipts),
            "semantic_edit_exception_declarations": list(declarations),
        }
    }


def _project(
    tmp_path: Path,
    *,
    baseline: bytes | None = BASELINE,
    candidate: bytes | None = CANDIDATE,
    gate: dict[str, Any] | None,
) -> SimpleNamespace:
    authority = tmp_path / "authority"
    candidate_root = tmp_path / "candidate"
    _write(authority, PATH, baseline)
    _write(candidate_root, PATH, candidate)
    hashes = {
        PATH: None if candidate is None else hashlib.sha256(candidate).hexdigest()
    }
    manager = SimpleNamespace(
        repo=authority,
        _QUALITY_REVIEW_SOURCE_CONTEXT_LINES=ProcessManager._QUALITY_REVIEW_SOURCE_CONTEXT_LINES,
        _QUALITY_REVIEW_SOURCE_MAX_BYTES=ProcessManager._QUALITY_REVIEW_SOURCE_MAX_BYTES,
        _QUALITY_REVIEW_SOURCE_TOTAL_MAX_BYTES=ProcessManager._QUALITY_REVIEW_SOURCE_TOTAL_MAX_BYTES,
    )
    evidence = quality_review_source_evidence(
        manager, SimpleNamespace(path=candidate_root), hashes
    )
    joins = semantic_edit_review_joins(
        hashes,
        candidate_root=candidate_root,
        baseline_root=authority,
        worker_mcp_gate=gate,
    )
    projected, scope = quality_review_scope.project_review_scope(
        authority_repo=authority,
        candidate_repo=candidate_root,
        changed_path_hashes=hashes,
        source_evidence=evidence,
        edit_joins=joins,
    )
    return SimpleNamespace(
        authority=authority,
        candidate_root=candidate_root,
        hashes=hashes,
        evidence=evidence,
        joins=joins,
        projected=projected,
        scope=scope,
    )


def _assert_full_file(result: SimpleNamespace, reason: str) -> None:
    assert result.scope["schema_id"] == quality_review_scope.REVIEW_SCOPE_SCHEMA_ID
    assert result.scope["paths"][PATH] == {
        "path": PATH,
        "review_scope": "full_file",
        "reason": reason,
    }
    # The exact evidence produced today: the very same row, untouched.
    assert result.projected[PATH] is result.evidence[PATH]


# ---------------------------------------------------------------------------
# The projection.
# ---------------------------------------------------------------------------


def test_joined_small_edit_projects_to_the_enclosing_function(tmp_path: Path) -> None:
    result = _project(tmp_path, gate=_gate(_small_edit_receipt()))

    assert result.joins[PATH] == {"joined": True, "reason": "receipts_joined"}
    row = result.scope["paths"][PATH]
    assert row["review_scope"] == "semantic_projection"
    assert row["reason"] == "receipts_joined"
    context = quality_review_scope.PROJECTION_CONTEXT_LINES
    assert [(item["start_line"], item["end_line"]) for item in row["ranges"]] == [
        (GAMMA_START - context, GAMMA_END + context)
    ]
    assert len(row["ranges"][0]["symbols"]) == 1
    assert row["ranges"][0]["symbols"][0].endswith("gamma")
    assert row["projected_lines"] < row["file_lines"] / 2
    assert row["impact_state"] == "graph_unavailable"
    assert row["impacted"] == []

    original = result.evidence[PATH]
    projected = result.projected[PATH]
    excerpt = projected["excerpt"]
    assert " def gamma(value):\n" in excerpt
    assert "-" + OLD_LINE in excerpt
    assert "+" + NEW_LINE in excerpt
    assert "def alpha" not in excerpt and "def epsilon" not in excerpt
    assert "# beta step" not in excerpt
    assert projected["excerpt_bytes"] == len(excerpt.encode("utf-8"))
    assert projected["diff_complete"] is True
    # Only the excerpt is bounded differently; segments and hashes stay exact.
    assert projected["segments"] == original["segments"]
    assert projected["candidate_sha256"] == original["candidate_sha256"]
    assert projected["source_bytes"] == original["source_bytes"]


def test_impacted_callers_and_tests_are_listed_when_the_graph_has_them(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    conn = sqlite3.connect(":memory:")
    conn.execute(
        "CREATE TABLE edges (file_path TEXT, kind TEXT, src_qualname TEXT, "
        "dst_name TEXT, dst_qualname TEXT, line INTEGER, evidence_label TEXT, "
        "confidence REAL)"
    )
    conn.executemany(
        "INSERT INTO edges VALUES (?,?,?,?,?,?,?,?)",
        [
            ("tests/test_module.py", "calls", "tests.test_gamma", "gamma", None, 7, "EXTRACTED", 1.0),
            ("src/app.py", "calls", "src.app.run", "gamma", None, 12, "EXTRACTED", 1.0),
            ("src/other.py", "calls", "src.other.go", "alpha", None, 3, "EXTRACTED", 1.0),
        ],
    )
    monkeypatch.setattr(quality_review_scope, "_graph_connection", lambda repo: conn)

    result = _project(tmp_path, gate=_gate(_small_edit_receipt()))

    row = result.scope["paths"][PATH]
    assert row["review_scope"] == "semantic_projection"
    assert row["impact_state"] == "resolved"
    assert row["impacted"] == [
        {"path": "src/app.py", "line": 12, "symbol": "src.app.run", "role": "caller"},
        {
            "path": "tests/test_module.py",
            "line": 7,
            "symbol": "tests.test_gamma",
            "role": "test",
        },
    ]


def test_build_lens_packet_carries_the_projection_to_every_lens(tmp_path: Path) -> None:
    result = _project(tmp_path, gate=_gate(_small_edit_receipt()))
    scoped = quality_review_scope.build_scoped_audits(
        authority_repo=result.authority,
        candidate_repo=result.candidate_root,
        task_id="task-nf893",
        packet_seed="req-nf893",
        created_at="2026-12-09T00:00:00Z",
        changed_path_hashes=result.hashes,
        source_evidence=result.projected,
        lenses=LENSES,
        review_scope=result.scope,
    )
    envelope = quality_review_scope.projected_line_span(result.scope, PATH)
    changed = scoped["correctness"]["packet"]["changed_paths"][0]
    assert (changed["line_start"], changed["line_end"]) == envelope

    packet = quality_reviewer.build_review_packet(
        request_id="req-nf893",
        task_id="task-nf893",
        claim_epoch=1,
        worker_provider="claude",
        changed_path_hashes=result.hashes,
        source_evidence=result.projected,
        scoped_audits=scoped,
        review_scope=result.scope,
    )
    section = packet["candidate"]["review_scope"]
    assert section["paths"][PATH]["review_scope"] == "semantic_projection"
    assert section["paths"][PATH]["reason"] == "receipts_joined"
    (source_row,) = packet["candidate"]["source_evidence"]
    assert source_row["excerpt"] == result.projected[PATH]["excerpt"]

    for lens in LENSES:
        lens_packet = quality_reviewer.build_lens_packet(packet, lens=lens)
        assert lens_packet["candidate"]["review_scope"] == section
        assert (
            lens_packet["candidate"]["source_evidence"]
            == packet["candidate"]["source_evidence"]
        )
        body = {k: v for k, v in lens_packet.items() if k != "packet_sha256"}
        assert lens_packet["packet_sha256"] == quality_reviewer._canonical_digest(body)


def test_packet_without_review_scope_is_unchanged_and_mismatch_is_refused(
    tmp_path: Path,
) -> None:
    result = _project(tmp_path, gate=None)
    kwargs: dict[str, Any] = {
        "request_id": "req-nf893",
        "task_id": "task-nf893",
        "claim_epoch": 1,
        "worker_provider": "claude",
        "changed_path_hashes": result.hashes,
        "source_evidence": result.evidence,
    }
    assert "review_scope" not in quality_reviewer.build_review_packet(**kwargs)["candidate"]
    with pytest.raises(quality_reviewer.ReviewerEvidenceError, match="review_scope_path_mismatch"):
        quality_reviewer.build_review_packet(
            **kwargs,
            review_scope={"schema_id": quality_review_scope.REVIEW_SCOPE_SCHEMA_ID, "paths": {}},
        )


# ---------------------------------------------------------------------------
# Fail closed: one test per fallback, each keeping today's exact evidence.
# ---------------------------------------------------------------------------


def test_fallback_without_any_receipt(tmp_path: Path) -> None:
    _assert_full_file(_project(tmp_path, gate=_gate()), "receipt_missing")


def test_fallback_when_the_ledger_is_unverified(tmp_path: Path) -> None:
    _assert_full_file(_project(tmp_path, gate=None), "ledger_unverified")


def test_fallback_when_the_receipt_does_not_match_the_candidate_bytes(
    tmp_path: Path,
) -> None:
    receipt = _small_edit_receipt()
    receipt["replacement_bytes"] += 1  # a raw write after the apply
    result = _project(tmp_path, gate=_gate(receipt))
    _assert_full_file(result, "receipt_candidate_bytes_mismatch")


def test_fallback_when_the_receipt_chain_does_not_start_at_the_baseline(
    tmp_path: Path,
) -> None:
    receipt = _small_edit_receipt()
    receipt["file_bytes"] += 7  # a raw write before the apply
    _assert_full_file(
        _project(tmp_path, gate=_gate(receipt)), "receipt_chain_bytes_mismatch"
    )


def test_fallback_when_the_receipt_joins_another_path(tmp_path: Path) -> None:
    receipt = _small_edit_receipt()
    receipt["path_sha256"] = semantic_edit_path_identifier("pkg/other.py")
    _assert_full_file(_project(tmp_path, gate=_gate(receipt)), "receipt_missing")


def test_fallback_for_a_new_file(tmp_path: Path) -> None:
    result = _project(
        tmp_path,
        baseline=None,
        gate=_gate(_whole_receipt(b"", CANDIDATE)),
    )
    _assert_full_file(result, "new_file")


def test_fallback_for_a_deleted_file(tmp_path: Path) -> None:
    result = _project(tmp_path, candidate=None, gate=_gate(_small_edit_receipt()))
    _assert_full_file(result, "deleted_file")


def test_fallback_for_a_whole_file_edit(tmp_path: Path) -> None:
    candidate = _module(
        {(name, 4): f"    value = value * 4  # {name} step 4\n" for name in NAMES}
    )
    result = _project(
        tmp_path, candidate=candidate, gate=_gate(_whole_receipt(BASELINE, candidate))
    )
    _assert_full_file(result, "projection_spans_most_of_file")


def test_fallback_for_a_declared_spans_most_of_file_exception(tmp_path: Path) -> None:
    declaration = {
        "path_sha256": semantic_edit_path_identifier(PATH),
        "exception": "spans_most_of_file",
    }
    result = _project(
        tmp_path, gate=_gate(_small_edit_receipt(), declarations=(declaration,))
    )
    _assert_full_file(result, "declared_exception:spans_most_of_file")


def test_fallback_for_unparseable_source(tmp_path: Path) -> None:
    broken_line = "    value = value + (4  # gamma step 4\n"
    candidate = _module({("gamma", 4): broken_line})
    receipt = _receipt(
        PATH,
        file_bytes=len(BASELINE),
        old_region_bytes=len(OLD_LINE.encode("utf-8")),
        replacement_bytes=len(broken_line.encode("utf-8")),
    )
    result = _project(tmp_path, candidate=candidate, gate=_gate(receipt))
    _assert_full_file(result, "unparseable_source:parse_error_fail_closed")


def test_fallback_when_the_impact_lookup_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    class _LockedGraph:
        closed = False

        def execute(self, *args: object, **kwargs: object) -> Any:
            raise sqlite3.OperationalError("database is locked")

        def close(self) -> None:
            _LockedGraph.closed = True

    monkeypatch.setattr(
        quality_review_scope, "_graph_connection", lambda repo: _LockedGraph()
    )
    result = _project(tmp_path, gate=_gate(_small_edit_receipt()))
    _assert_full_file(result, "impact_lookup_failed:OperationalError")
    assert _LockedGraph.closed is True


def test_fallback_when_non_dict_rows_fill_the_ledger_cap(tmp_path: Path) -> None:
    gate = _gate(_small_edit_receipt())
    gate["verification"]["semantic_edit_apply_receipts"].extend(["junk"] * 127)
    _assert_full_file(_project(tmp_path, gate=gate), "receipts_truncated_at_ledger_cap")
