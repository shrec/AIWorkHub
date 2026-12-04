"""NF-2026-01187: a parser error already present in the baseline must not fail builtin:syntax.

The tree-sitter branch fails a candidate only when the baseline file also fails with
the same grammar and the candidate has no more ERROR/MISSING nodes. Every test drives
``run_builtin_static_checks`` itself.
"""

from __future__ import annotations

from pathlib import Path

from aiworkhub import quality_evidence

CLEAN_TSX = "export const a: number = 1;\nexport const b = 1;\n"
BAD_TSX = "export const a: number = ;\n"
BAD_TWICE_TSX = "export const a: number = ;\nexport const c: number = ;\n"


def _write(root: Path, relative: str, text: str) -> str:
    target = root / relative
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding="utf-8")
    return relative


def _syntax(root: Path, baseline: Path | None, relative: str) -> quality_evidence.EvidenceCheck:
    checks = quality_evidence.run_builtin_static_checks(
        root, changed_paths=[relative], baseline_root=baseline
    )
    return next(row for row in checks if row.check_id == f"builtin:syntax:{relative}")


def test_pre_existing_tree_sitter_error_unchanged_passes(tmp_path):
    baseline = tmp_path / "baseline"
    candidate = tmp_path / "candidate"
    relative = _write(baseline, "src/Badge.tsx", BAD_TSX + "export const b = 1;\n")
    _write(candidate, relative, BAD_TSX + "export const b = 2;\n")
    check = _syntax(candidate, baseline, relative)
    assert check.status == quality_evidence.STATUS_PASSED, check.summary
    assert check.command == ("tree-sitter", "tsx")
    assert "pre-existing" in check.summary
    # The original parser error stays visible as an observation in the summary.
    assert "line 1:" in check.summary
    assert check.error == ""


def test_error_added_over_clean_baseline_fails(tmp_path):
    baseline = tmp_path / "baseline"
    candidate = tmp_path / "candidate"
    relative = _write(baseline, "src/Badge.tsx", CLEAN_TSX)
    _write(candidate, relative, BAD_TSX)
    check = _syntax(candidate, baseline, relative)
    assert check.status == quality_evidence.STATUS_FAILED
    assert "line 1:" in check.error


def test_new_file_with_error_fails(tmp_path):
    baseline = tmp_path / "baseline"
    baseline.mkdir()
    candidate = tmp_path / "candidate"
    relative = _write(candidate, "src/New.tsx", BAD_TSX)
    check = _syntax(candidate, baseline, relative)
    assert check.status == quality_evidence.STATUS_FAILED
    assert "line 1:" in check.error


def test_candidate_with_more_errors_than_baseline_fails(tmp_path):
    baseline = tmp_path / "baseline"
    candidate = tmp_path / "candidate"
    relative = _write(baseline, "src/Badge.tsx", BAD_TSX)
    _write(candidate, relative, BAD_TWICE_TSX)
    check = _syntax(candidate, baseline, relative)
    assert check.status == quality_evidence.STATUS_FAILED
    assert "line 1:" in check.error


def test_unreadable_baseline_fails_closed(tmp_path):
    baseline = tmp_path / "baseline"
    candidate = tmp_path / "candidate"
    relative = "src/Badge.tsx"
    # A directory where the baseline file should be is not a readable regular file.
    (baseline / relative).mkdir(parents=True)
    _write(candidate, relative, BAD_TSX)
    check = _syntax(candidate, baseline, relative)
    assert check.status == quality_evidence.STATUS_FAILED
    assert "line 1:" in check.error


def test_missing_baseline_root_fails_closed(tmp_path):
    candidate = tmp_path / "candidate"
    relative = _write(candidate, "src/Badge.tsx", BAD_TSX)
    check = _syntax(candidate, None, relative)
    assert check.status == quality_evidence.STATUS_FAILED
    assert "line 1:" in check.error
