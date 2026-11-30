"""NF-2026-01058: citation drift is content-anchored and only judges stale doc lines.

Three false-positive sources on hosted projects:

* a citation on a doc line the candidate itself added or rewrote is the
  author's current claim, not drift -- only doc lines byte-identical between
  base and candidate are evaluated;
* a cited code line is resolved by its base TEXT in the candidate file, so a
  block moved by a non-uniform amount still resolves (``moved`` with the right
  line) and only vanished text is ``target_changed``;
* a doc carrying ``<!-- citations-frozen: <reason> -->`` is skipped and
  reported as frozen, never as drift rows.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from aiworkhub import quality_evidence

# Only the tests that build a real repo need native git (NF-2026-01044); the
# ``test_pure_*`` tests below run everywhere.
git_backed = pytest.mark.usefixtures("native_git_cwd_or_skip")

OLD_LINES = [f"line_{n} = {n}" for n in range(1, 21)]
INSERTED = ["new_a", "new_b", "new_c", *OLD_LINES]


def _write(root: Path, files: dict[str, str]) -> None:
    for relative, text in files.items():
        target = root / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")


def _pair(
    tmp_path: Path,
    new_lines: list[str],
    docs: dict[str, str],
    *,
    base_docs: dict[str, str] | None = None,
    old_lines: list[str] | None = None,
) -> tuple[Path, Path]:
    baseline = tmp_path / "base"
    _write(
        baseline,
        {"src/m.py": "\n".join(old_lines or OLD_LINES) + "\n", **(base_docs or {})},
    )
    candidate = tmp_path / "cand"
    files = {"src/m.py": "\n".join(new_lines) + "\n", **docs}
    _write(candidate, files)
    subprocess.run(["git", "init", "-q", str(candidate)], check=True)
    subprocess.run(["git", "-C", str(candidate), "add", "--", *files], check=True)
    return baseline, candidate


def _rows(baseline: Path, candidate: Path, changed: list[str], **kwargs):
    return quality_evidence.run_citation_drift_checks(
        baseline, candidate, changed_paths=changed, **kwargs
    )


# 1. Only doc lines unchanged by the candidate are evaluated.


@git_backed
def test_citation_on_a_doc_line_the_candidate_rewrote_is_not_reported(tmp_path):
    base_doc = "See src/m.py:4 for the old claim.\nStale src/m.py:10 here.\n"
    cand_doc = "See src/m.py:13 for the new claim.\nStale src/m.py:10 here.\n"
    baseline, candidate = _pair(
        tmp_path, INSERTED, {"docs/d.md": cand_doc}, base_docs={"docs/d.md": base_doc}
    )
    rows = _rows(baseline, candidate, ["src/m.py", "docs/d.md"])
    # Positive control: the untouched line 2 still reports its stale citation.
    assert [(r["doc_line"], r["status"], r["replacement"]) for r in rows] == [
        (2, "moved", "src/m.py:13")
    ]


@git_backed
def test_inserted_doc_line_is_not_reported_but_shifted_unchanged_line_is(tmp_path):
    base_doc = "Intro.\nStale src/m.py:10 here.\n"
    cand_doc = "Intro.\nAdded claim src/m.py:2 now.\nStale src/m.py:10 here.\n"
    baseline, candidate = _pair(
        tmp_path, INSERTED, {"docs/d.md": cand_doc}, base_docs={"docs/d.md": base_doc}
    )
    rows = _rows(baseline, candidate, ["src/m.py", "docs/d.md"])
    assert [(r["doc_line"], r["citation"], r["replacement"]) for r in rows] == [
        (3, "src/m.py:10", "src/m.py:13")
    ]


@git_backed
def test_doc_the_candidate_added_yields_no_rows(tmp_path):
    baseline, candidate = _pair(tmp_path, INSERTED, {"docs/new.md": "See src/m.py:10.\n"})
    assert _rows(baseline, candidate, ["src/m.py", "docs/new.md"]) == []


@git_backed
def test_doc_untouched_by_candidate_and_absent_at_base_is_still_evaluated(tmp_path):
    baseline, candidate = _pair(tmp_path, INSERTED, {"docs/d.md": "See src/m.py:10.\n"})
    rows = _rows(baseline, candidate, ["src/m.py"])
    assert [r["replacement"] for r in rows] == ["src/m.py:13"]


# 2. Cited code lines are resolved by content, never by a fixed offset.


@git_backed
def test_non_uniform_move_resolves_each_citation_by_content(tmp_path):
    swapped = [*OLD_LINES[10:], *OLD_LINES[:10]]
    doc = "First src/m.py:3 and second src/m.py:15 and range src/m.py:2-4.\n"
    baseline, candidate = _pair(tmp_path, swapped, {"docs/d.md": doc})
    rows = _rows(baseline, candidate, ["src/m.py"])
    assert [(r["citation"], r["status"], r["new_line"], r["replacement"]) for r in rows] == [
        ("src/m.py:3", "moved", 13, "src/m.py:13"),
        ("src/m.py:15", "moved", 5, "src/m.py:5"),
        ("src/m.py:2-4", "moved", 12, "src/m.py:12-14"),
    ]


@git_backed
def test_cited_line_whose_text_vanished_is_target_changed(tmp_path):
    swapped = [*OLD_LINES[10:], *OLD_LINES[:10]]
    swapped[swapped.index("line_7 = 7")] = "line_7 = 'rewritten'"
    baseline, candidate = _pair(tmp_path, swapped, {"docs/d.md": "Gone src/m.py:7.\n"})
    rows = _rows(baseline, candidate, ["src/m.py"])
    assert [(r["status"], r["new_line"], r["replacement"]) for r in rows] == [
        ("target_changed", None, None)
    ]


@git_backed
def test_range_whose_ends_resolve_out_of_order_is_target_changed(tmp_path):
    swapped = [*OLD_LINES[10:], *OLD_LINES[:10]]
    baseline, candidate = _pair(tmp_path, swapped, {"docs/d.md": "Span src/m.py:9-12.\n"})
    rows = _rows(baseline, candidate, ["src/m.py"])
    assert [(r["status"], r["replacement"]) for r in rows] == [("target_changed", None)]


@git_backed
def test_duplicate_text_resolves_to_the_aligned_occurrence(tmp_path):
    old = ["a = 1", "pass", "b = 2", "pass", "c = 3"]
    new = ["x = 0", *old]
    baseline, candidate = _pair(
        tmp_path, new, {"docs/d.md": "Second src/m.py:4.\n"}, old_lines=old
    )
    rows = _rows(baseline, candidate, ["src/m.py"])
    assert [r["replacement"] for r in rows] == ["src/m.py:5"]


@git_backed
def test_duplicate_text_without_alignment_picks_nearest_occurrence(tmp_path):
    mids = [f"mid_{n} = {n}" for n in range(8)]
    old = ["alpha = 0", "pass", "omega = 1", *mids]
    # The cited ``pass`` (line 2) lost both neighbours, so no diff block aligns
    # it; copies now sit at 10 and 12 and the nearer one to line 2 wins.
    new = [*mids, "beta = 2", "pass", "gamma = 3", "pass"]
    baseline, candidate = _pair(
        tmp_path, new, {"docs/d.md": "Cite src/m.py:2.\n"}, old_lines=old
    )
    rows = _rows(baseline, candidate, ["src/m.py"])
    assert [(r["status"], r["replacement"]) for r in rows] == [("moved", "src/m.py:10")]


# 3. ``<!-- citations-frozen: <reason> -->`` skips the doc.


@git_backed
def test_frozen_doc_produces_no_drift_rows_and_is_reported_frozen(tmp_path):
    docs = {
        "docs/frozen.md": (
            "<!-- citations-frozen: historical release notes -->\nSee src/m.py:10.\n"
        ),
        "docs/live.md": "See src/m.py:10.\n",
    }
    baseline, candidate = _pair(tmp_path, INSERTED, docs)
    frozen: list[dict] = []
    rows = _rows(baseline, candidate, ["src/m.py"], frozen_docs=frozen)
    assert [(r["doc"], r["replacement"]) for r in rows] == [("docs/live.md", "src/m.py:13")]
    assert frozen == [
        {"doc": "docs/frozen.md", "reason": "historical release notes", "status": "frozen"}
    ]
    assert all(r["status"] != "frozen" for r in rows)


@git_backed
def test_frozen_marker_without_reason_does_not_freeze(tmp_path):
    docs = {"docs/d.md": "<!-- citations-frozen: -->\nSee src/m.py:10.\n"}
    baseline, candidate = _pair(tmp_path, INSERTED, docs)
    frozen: list[dict] = []
    rows = _rows(baseline, candidate, ["src/m.py"], frozen_docs=frozen)
    assert [r["replacement"] for r in rows] == ["src/m.py:13"]
    assert frozen == []


@git_backed
def test_review_ready_gate_records_frozen_docs_apart_from_drift(tmp_path):
    docs = {
        "docs/frozen.md": "<!-- citations-frozen: archived -->\nSee src/m.py:10.\n",
        "docs/live.md": "See src/m.py:10.\n",
    }
    baseline, candidate = _pair(tmp_path, INSERTED, docs)
    gate = quality_evidence.run_review_ready_quality_gate(
        candidate, changed_paths=["src/m.py"], canonical_repo=baseline
    )
    assert [r["doc"] for r in gate["review_ready_citation_drift"]] == ["docs/live.md"]
    assert gate["review_ready_citation_drift_frozen"] == [
        {"doc": "docs/frozen.md", "reason": "archived", "status": "frozen"}
    ]


# 4. Git-free tests of the same seams. NF-2026-01044: native git cannot read
#    its cwd in the AppContainer validation lane, so these build no repo and
#    carry no git skip; the end-to-end ones replace only the ``git ls-files``
#    doc listing with a deterministic walk of the candidate tree.

SWAPPED = [*OLD_LINES[10:], *OLD_LINES[:10]]


def _text(lines: list[str]) -> str:
    return "\n".join(lines) + "\n"


def _resolve(
    old_line: int, new_lines: list[str], old_lines: list[str] | None = None
) -> int | None:
    resolver = quality_evidence._citation_content_resolver(
        _text(old_lines or OLD_LINES), _text(new_lines)
    )
    return quality_evidence._resolve_cited_line(old_line, resolver)


def _write_lf(root: Path, files: dict[str, str]) -> None:
    for relative, text in files.items():
        target = root / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(text.encode("utf-8"))


def _fake_ls_files(monkeypatch: pytest.MonkeyPatch, candidate: Path) -> None:
    def fake(argv, **_kwargs):
        assert argv[:3] == ["git", "-C", str(candidate)] and "ls-files" in argv, argv
        docs = sorted(p.relative_to(candidate).as_posix() for p in candidate.rglob("*.md"))
        listing = "".join(f"{doc}\0" for doc in docs).encode("utf-8")
        return subprocess.CompletedProcess(argv, 0, stdout=listing, stderr=b"")

    monkeypatch.setattr(quality_evidence.subprocess, "run", fake)


def _pure_pair(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    new_lines: list[str],
    docs: dict[str, str],
    *,
    base_docs: dict[str, str] | None = None,
) -> tuple[Path, Path]:
    baseline = tmp_path / "base"
    candidate = tmp_path / "cand"
    _write_lf(baseline, {"src/m.py": _text(OLD_LINES), **(base_docs or {})})
    _write_lf(candidate, {"src/m.py": _text(new_lines), **docs})
    _fake_ls_files(monkeypatch, candidate)
    return baseline, candidate


def test_pure_moved_line_with_kept_content_resolves_to_its_new_line():
    # Non-uniform move: base 1-10 went down by 10, base 11-20 up by 10.
    assert _resolve(3, SWAPPED) == 13
    assert _resolve(15, SWAPPED) == 5
    assert _resolve(10, INSERTED) == 13


def test_pure_unmoved_line_with_kept_content_resolves_in_place():
    rewritten = list(OLD_LINES)
    rewritten[6] = "line_7 = 'rewritten'"
    assert _resolve(9, rewritten) == 9


def test_pure_cited_line_whose_content_changed_is_unresolved():
    rewritten = list(SWAPPED)
    rewritten[rewritten.index("line_7 = 7")] = "line_7 = 'rewritten'"
    assert _resolve(7, rewritten) is None
    assert _resolve(0, SWAPPED) is None
    assert _resolve(99, SWAPPED) is None


def test_pure_duplicate_text_prefers_aligned_then_nearest_occurrence():
    old = ["a = 1", "pass", "b = 2", "pass", "c = 3"]
    assert _resolve(4, ["x = 0", *old], old) == 5
    mids = [f"mid_{n} = {n}" for n in range(8)]
    old_far = ["alpha = 0", "pass", "omega = 1", *mids]
    new_far = [*mids, "beta = 2", "pass", "gamma = 3", "pass"]
    assert _resolve(2, new_far, old_far) == 10


def test_pure_doc_line_the_candidate_rewrote_or_added_is_not_selected():
    base_doc = "Intro.\nSee src/m.py:4 old claim.\nStale src/m.py:10 here.\n"
    cand_doc = (
        "Intro.\nAdded src/m.py:2 now.\nSee src/m.py:13 new claim.\nStale src/m.py:10 here.\n"
    )
    selected = set(quality_evidence._citation_line_map(base_doc, cand_doc).values())
    assert {1, 4} <= selected
    assert not {2, 3} & selected


def test_pure_unchanged_doc_lines_partition(tmp_path):
    base_doc = "Intro.\nSee src/m.py:4.\nStale src/m.py:10.\n"
    cand_doc = "Intro.\nSee src/m.py:13.\nStale src/m.py:10.\n"
    _write_lf(tmp_path, {"docs/d.md": base_doc})
    unchanged = quality_evidence._unchanged_doc_lines
    assert unchanged(tmp_path, "docs/d.md", cand_doc, {"docs/d.md"}) == {1, 3, 4}
    assert unchanged(tmp_path, "docs/d.md", base_doc, set()) is None
    assert unchanged(tmp_path, "docs/new.md", cand_doc, {"docs/new.md"}) == set()
    assert unchanged(tmp_path, "docs/new.md", cand_doc, set()) is None


def test_pure_citations_frozen_marker_reason():
    reason = quality_evidence._citations_frozen_reason
    assert reason("<!-- citations-frozen: release notes -->\nSee src/m.py:10.\n") == (
        "release notes"
    )
    assert reason("<!--citations-frozen:archived-->") == "archived"
    assert reason("<!-- citations-frozen: -->\nSee src/m.py:10.\n") is None
    assert reason("See src/m.py:10.\n") is None
    cap = quality_evidence.CITATION_DRIFT_MAX_FROZEN_REASON_CHARS
    assert reason("<!-- citations-frozen: " + "x" * (cap + 50) + " -->") == "x" * cap


def test_pure_end_to_end_rewritten_doc_line_skipped_and_non_uniform_move(
    tmp_path, monkeypatch
):
    base_doc = "See src/m.py:4 old claim.\nFirst src/m.py:3 and second src/m.py:15.\n"
    cand_doc = "See src/m.py:14 new claim.\nFirst src/m.py:3 and second src/m.py:15.\n"
    baseline, candidate = _pure_pair(
        tmp_path, monkeypatch, SWAPPED, {"docs/d.md": cand_doc},
        base_docs={"docs/d.md": base_doc},
    )
    rows = _rows(baseline, candidate, ["src/m.py", "docs/d.md"])
    assert [(r["doc_line"], r["citation"], r["status"], r["replacement"]) for r in rows] == [
        (2, "src/m.py:3", "moved", "src/m.py:13"),
        (2, "src/m.py:15", "moved", "src/m.py:5"),
    ]


def test_pure_end_to_end_vanished_text_is_target_changed_kept_text_moves_by_content(
    tmp_path, monkeypatch
):
    rewritten = list(SWAPPED)
    rewritten[rewritten.index("line_7 = 7")] = "line_7 = 'rewritten'"
    doc = "Gone src/m.py:7 and kept src/m.py:9.\n"
    baseline, candidate = _pure_pair(tmp_path, monkeypatch, rewritten, {"docs/d.md": doc})
    rows = _rows(baseline, candidate, ["src/m.py"])
    assert [(r["citation"], r["status"], r["new_line"], r["replacement"]) for r in rows] == [
        ("src/m.py:7", "target_changed", None, None),
        ("src/m.py:9", "moved", 19, "src/m.py:19"),
    ]


def test_pure_end_to_end_frozen_doc_is_reported_frozen_not_drift(tmp_path, monkeypatch):
    docs = {
        "docs/frozen.md": "<!-- citations-frozen: archived -->\nSee src/m.py:10.\n",
        "docs/live.md": "See src/m.py:10.\n",
    }
    baseline, candidate = _pure_pair(tmp_path, monkeypatch, INSERTED, docs)
    frozen: list[dict] = []
    rows = _rows(baseline, candidate, ["src/m.py"], frozen_docs=frozen)
    assert [(r["doc"], r["replacement"]) for r in rows] == [("docs/live.md", "src/m.py:13")]
    assert frozen == [{"doc": "docs/frozen.md", "reason": "archived", "status": "frozen"}]
