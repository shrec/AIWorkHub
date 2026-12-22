"""NF-2026-03006: a truncated bodygrep page with fewer matches than the budget continues."""

from __future__ import annotations

from pathlib import Path

import pytest

from aiworkhub import source_graph as sg
from aiworkhub.repository_state import bootstrap_repository

NEEDLE = "NF03006_SPLIT_NEEDLE"
PAGE_FILES = 64  # scan_file_cap for budget=2
BUDGET = 2
EARLY = "aa_early/hit.py"
LATE = "zz_late/hit.py"


@pytest.fixture(autouse=True)
def _full_scan_without_literal_index(monkeypatch):
    # NF-2026-00863: pin the capped full-scan walk; the literal index would prune filler.
    monkeypatch.setattr(sg, "BODYGREP_LITERAL_INDEX_ENABLED", False)
    # The page-count bound is under test, not the wall clock; the time-bound test
    # patches its own 0.0 in its body, after this fixture.
    monkeypatch.setattr(sg, "BODYGREP_EXTRA_PAGES_SECONDS", 600.0)


def _repo(tmp_path: Path, filler: int, late_hits: int = 1) -> Path:
    root = tmp_path / "grep"
    root.mkdir()
    bootstrap_repository(root, repo_name="grep")
    for index in range(filler):
        path = root / "pkg" / f"f{index:04d}.py"
        path.parent.mkdir(exist_ok=True)
        path.write_text(f"def f{index}():\n    return {index}\n", encoding="utf-8")
    early = root / "aa_early" / "hit.py"
    early.parent.mkdir()
    early.write_text(f"VALUE = '{NEEDLE}'\n", encoding="utf-8")
    late = root / "zz_late" / "hit.py"
    late.parent.mkdir()
    late.write_text(
        "".join(f"VALUE_{n} = '{NEEDLE}'\n" for n in range(late_hits)), encoding="utf-8",
    )
    sg.build_index(root, incremental=False)
    sg._bodygrep_cache_clear()
    return root


def _manual_pages(repo: Path, pages: int) -> tuple[list[dict], str | None]:
    """Concatenate ``pages`` manually paged bodygrep pages (or fewer when the scan ends)."""
    # A cache hit skips the file cap, so the probe must start from a cold cache.
    sg._bodygrep_cache_clear()
    rows: list[dict] = []
    cursor: str | None = None
    for _ in range(pages):
        page = sg._bodygrep_query_page(repo, NEEDLE, BUDGET, cursor=cursor)
        rows.extend(page["matches"])
        cursor = page["next_cursor"]
        if not cursor:
            break
    return rows, cursor


def test_partial_page_continues_and_equals_manual_paging(tmp_path):
    repo = _repo(tmp_path, PAGE_FILES + 6)
    first_page = sg._bodygrep_query_page(repo, NEEDLE, BUDGET)
    assert [row["file_path"] for row in first_page["matches"]] == [EARLY]
    assert first_page["scan_truncated"] is True and first_page["next_cursor"]
    sg._bodygrep_cache_clear()

    result = sg.bodygrep_query(repo, NEEDLE, BUDGET)
    assert [row["file_path"] for row in result["matches"]] == [EARLY, LATE]
    assert result["pages_scanned"] >= 2
    assert result["files_scanned"] > PAGE_FILES
    assert result["cursor"] is None
    assert result["result_state"] == "complete"
    assert "hint" not in result

    manual_rows, manual_cursor = _manual_pages(repo, result["pages_scanned"])
    assert result["matches"] == manual_rows
    assert result["next_cursor"] == manual_cursor


def test_last_page_rows_are_never_trimmed_to_the_budget(tmp_path):
    repo = _repo(tmp_path, PAGE_FILES + 6, late_hits=BUDGET)
    result = sg.bodygrep_query(repo, NEEDLE, BUDGET)
    assert len(result["matches"]) == 1 + BUDGET > BUDGET
    assert result["pages_scanned"] == 2

    manual_rows, manual_cursor = _manual_pages(repo, result["pages_scanned"])
    assert result["matches"] == manual_rows
    # Resuming continues exactly after the last row, never re-offering one.
    assert result["next_cursor"] == manual_cursor
    assert result["result_state"] == "incomplete"


def test_time_bound_stops_after_page_one_with_hits_hint(tmp_path, monkeypatch):
    repo = _repo(tmp_path, PAGE_FILES + 6)
    monkeypatch.setattr(sg, "BODYGREP_EXTRA_PAGES_SECONDS", 0.0)
    result = sg.bodygrep_query(repo, NEEDLE, BUDGET)
    assert result["pages_scanned"] == 1
    assert [row["file_path"] for row in result["matches"]] == [EARLY]
    assert result["next_cursor"]
    assert result["result_state"] == "incomplete"
    total = sg._bodygrep_indexed_file_count(repo)
    assert result["hint"] == (
        f"1 hits in the first {result['files_scanned']} of {total} indexed files; "
        "pass next_cursor or a target prefix"
    )

    resumed = sg.bodygrep_query(repo, NEEDLE, BUDGET, cursor=result["next_cursor"])
    assert [row["file_path"] for row in resumed["matches"]] == [LATE]
