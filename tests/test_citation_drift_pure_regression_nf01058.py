"""NF-2026-01058 regression: pre-existing citation_drift behaviour, git-free.

These drive only the public ``run_citation_drift_checks`` entry point, so they
hold on the base revision too. NF-2026-01044: native git cannot read its cwd
in the AppContainer validation lane, so no repo is built; the single
``git ls-files`` doc listing is replaced by a deterministic walk of the
candidate tree and any other subprocess call fails the test loudly.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from aiworkhub import quality_evidence

OLD_LINES = [f"line_{n} = {n}" for n in range(1, 21)]
INSERTED = ["new_a", "new_b", "new_c", *OLD_LINES]


def _text(lines: list[str]) -> str:
    return "\n".join(lines) + "\n"


def _write_lf(root: Path, files: dict[str, str]) -> None:
    for relative, text in files.items():
        target = root / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(text.encode("utf-8"))


def _pair(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    new_lines: list[str],
    docs: dict[str, str],
) -> tuple[Path, Path]:
    """Base and candidate trees; ``docs`` are identical in both (unchanged docs)."""
    baseline = tmp_path / "base"
    candidate = tmp_path / "cand"
    _write_lf(baseline, {"src/m.py": _text(OLD_LINES), **docs})
    _write_lf(candidate, {"src/m.py": _text(new_lines), **docs})

    def fake_run(argv, **_kwargs):
        assert argv[0] == "git" and "ls-files" in argv, argv
        names = sorted(p.relative_to(candidate).as_posix() for p in candidate.rglob("*.md"))
        listing = "".join(f"{name}\0" for name in names).encode("utf-8")
        return subprocess.CompletedProcess(argv, 0, stdout=listing, stderr=b"")

    monkeypatch.setattr(quality_evidence.subprocess, "run", fake_run)
    return baseline, candidate


def _rows(baseline: Path, candidate: Path, changed: list[str]) -> list[dict]:
    return quality_evidence.run_citation_drift_checks(
        baseline, candidate, changed_paths=changed
    )


def _rewritten_line_7() -> list[str]:
    lines = list(OLD_LINES)
    lines[6] = "line_7 = 'rewritten'"
    return lines


def test_unchanged_doc_line_citing_rewritten_code_is_still_flagged(tmp_path, monkeypatch):
    baseline, candidate = _pair(
        tmp_path, monkeypatch, _rewritten_line_7(), {"docs/d.md": "See src/m.py:7.\n"}
    )
    rows = _rows(baseline, candidate, ["src/m.py"])
    assert [
        (r["doc"], r["doc_line"], r["citation"], r["target_path"], r["status"], r["replacement"])
        for r in rows
    ] == [("docs/d.md", 1, "src/m.py:7", "src/m.py", "target_changed", None)]


def test_unchanged_doc_line_citing_shifted_code_is_reported_moved(tmp_path, monkeypatch):
    baseline, candidate = _pair(
        tmp_path, monkeypatch, INSERTED, {"docs/d.md": "Intro.\nSee src/m.py:10.\n"}
    )
    rows = _rows(baseline, candidate, ["src/m.py"])
    assert [(r["doc_line"], r["status"], r["old_line"], r["replacement"]) for r in rows] == [
        (2, "moved", 10, "src/m.py:13")
    ]


def test_doc_without_a_citation_yields_no_finding(tmp_path, monkeypatch):
    docs = {
        "docs/d.md": "Mentions src/m.py but cites no line.\n",
        "docs/other.md": "Nothing to see.\n",
    }
    baseline, candidate = _pair(tmp_path, monkeypatch, _rewritten_line_7(), docs)
    assert _rows(baseline, candidate, ["src/m.py"]) == []


def test_citation_of_an_untouched_code_line_yields_no_finding(tmp_path, monkeypatch):
    baseline, candidate = _pair(
        tmp_path, monkeypatch, _rewritten_line_7(), {"docs/d.md": "See src/m.py:9.\n"}
    )
    assert _rows(baseline, candidate, ["src/m.py"]) == []


def test_no_changed_code_path_yields_no_finding(tmp_path, monkeypatch):
    baseline, candidate = _pair(
        tmp_path, monkeypatch, OLD_LINES, {"docs/d.md": "See src/m.py:7.\n"}
    )
    assert _rows(baseline, candidate, ["docs/d.md"]) == []
