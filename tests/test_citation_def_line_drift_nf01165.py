"""NF-2026-01165: a citation of a rewritten ``def`` line resolves via the symbol.

Git-free (NF-2026-01044: native git cannot read its cwd in the AppContainer
validation lane): the single ``git ls-files`` doc listing is replaced by a
deterministic walk of the candidate tree and any other subprocess call fails
the test loudly. Helpers mirror tests/test_citation_drift_pure_regression_nf01058.py.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from aiworkhub import quality_evidence

OLD_LINES = ["# h", "def f(a):", "    return a"]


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


def _rows(baseline: Path, candidate: Path) -> list[dict]:
    return quality_evidence.run_citation_drift_checks(
        baseline, candidate, changed_paths=["src/m.py"]
    )


def test_def_line_signature_rewritten_in_place_yields_no_row(tmp_path, monkeypatch):
    baseline, candidate = _pair(
        tmp_path,
        monkeypatch,
        ["# h", "def f(a, b):", "    return a"],
        {"docs/d.md": "See src/m.py:2.\n"},
    )
    assert _rows(baseline, candidate) == []


def test_def_line_signature_rewritten_and_shifted_is_reported_moved(tmp_path, monkeypatch):
    baseline, candidate = _pair(
        tmp_path,
        monkeypatch,
        ["# h", "x = 1", "y = 2", "def f(a, b):", "    return a"],
        {"docs/d.md": "See src/m.py:2.\n"},
    )
    rows = _rows(baseline, candidate)
    assert [
        (
            r["citation"],
            r["status"],
            r["old_line"],
            r["new_line"],
            r["replacement"],
            r["suggested_citation"],
        )
        for r in rows
    ] == [
        (
            "src/m.py:2",
            quality_evidence.CITATION_DRIFT_STATUS_MOVED,
            2,
            4,
            "src/m.py:4",
            "src/m.py::f",
        )
    ]


def test_rewritten_body_line_is_still_target_changed(tmp_path, monkeypatch):
    baseline, candidate = _pair(
        tmp_path,
        monkeypatch,
        ["# h", "def f(a, b):", "    return a + b"],
        {"docs/d.md": "See src/m.py:3.\n"},
    )
    rows = _rows(baseline, candidate)
    assert [(r["citation"], r["status"], r["replacement"]) for r in rows] == [
        ("src/m.py:3", quality_evidence.CITATION_DRIFT_STATUS_TARGET_CHANGED, None)
    ]
