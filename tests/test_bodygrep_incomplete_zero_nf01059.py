"""NF-2026-01059: a scan-truncated zero-hit bodygrep page reads as incomplete."""

from __future__ import annotations

from pathlib import Path

import pytest

from aiworkhub import source_graph as sg
from aiworkhub.repository_state import bootstrap_repository

NEEDLE = "NF01059_LATE_NEEDLE"
PAGE_FILES = 64  # scan_file_cap for budget=1


@pytest.fixture(autouse=True)
def _full_scan_without_literal_index(monkeypatch):
    # NF-2026-00863: these tests pin the capped full-scan walk; the persistent
    # literal index (on by default) would prune the filler files.
    monkeypatch.setattr(sg, "BODYGREP_LITERAL_INDEX_ENABLED", False)


def _repo(tmp_path: Path, filler: int) -> Path:
    root = tmp_path / "grep"
    root.mkdir()
    bootstrap_repository(root, repo_name="grep")
    for index in range(filler):
        path = root / "pkg" / f"f{index:04d}.py"
        path.parent.mkdir(exist_ok=True)
        path.write_text(f"def f{index}():\n    return {index}\n", encoding="utf-8")
    late = root / "zz_late" / "hit.py"
    late.parent.mkdir()
    late.write_text(f"VALUE = '{NEEDLE}'\n", encoding="utf-8")
    sg.build_index(root, incremental=False)
    sg._bodygrep_cache_clear()
    return root


def test_truncated_zero_hit_is_incomplete_not_negative(tmp_path):
    repo = _repo(tmp_path, PAGE_FILES * (sg.BODYGREP_EXTRA_PAGES + 4))
    result = sg.bodygrep_query(repo, NEEDLE, 1)
    assert result["matches"] == []
    assert result["scan_truncated"] is True
    assert result["next_cursor"]
    assert result["result_state"] == "incomplete"
    assert result["files_scanned"] == PAGE_FILES * result["pages_scanned"]
    assert result["files_total"] == sg._bodygrep_indexed_file_count(repo)
    assert result["files_total"] > result["files_scanned"]
    assert "next_cursor" in result["hint"] and "target" in result["hint"]


def test_complete_zero_hit_scan_is_complete(tmp_path):
    repo = _repo(tmp_path, 3)
    result = sg.bodygrep_query(repo, "ABSENT_NF01059_TERM", 1)
    assert result["matches"] == []
    assert result["scan_truncated"] is False
    assert result["next_cursor"] is None
    assert result["result_state"] == "complete"
    assert "files_total" not in result
    assert "hint" not in result


def test_page_with_hits_only_gains_result_state(tmp_path):
    repo = _repo(tmp_path, 3)
    page = sg._bodygrep_query_page(repo, NEEDLE, 8)
    sg._bodygrep_cache_clear()
    result = sg.bodygrep_query(repo, NEEDLE, 8)
    assert len(result["matches"]) == 1
    assert result["result_state"] == "complete"
    assert "files_total" not in result and "hint" not in result
    assert set(result) - set(page) == {"result_state", "pages_scanned"}
    assert result["matches"] == page["matches"]


def _stub_page(monkeypatch, **fields):
    page = {
        "matches": [],
        "files_scanned": 5,
        "bytes_scanned": 50,
        "cache_hits": 0,
        "scan_truncated": False,
        "next_cursor": None,
        "oversized_files_skipped": 0,
        "oversized_files": [],
        "target": None,
    }
    page.update(fields)
    monkeypatch.setattr(sg, "_bodygrep_query_page", lambda *a, **k: dict(page))
    monkeypatch.setattr(sg, "_bodygrep_indexed_file_count", lambda _root: 9)


def test_oversized_skip_without_cap_or_cursor_is_incomplete(tmp_path, monkeypatch):
    _stub_page(
        monkeypatch, oversized_files_skipped=1, oversized_files=["big/blob.py"],
    )
    result = sg.bodygrep_query(tmp_path, "ABSENT", 1)
    assert result["result_state"] == "incomplete"
    assert "1 oversized file(s) were not searched" in result["hint"]
    assert "scan cap" not in result["hint"]


def test_cap_hit_without_oversized_or_cursor_names_no_zero_oversized(
    tmp_path, monkeypatch,
):
    _stub_page(monkeypatch, scan_truncated=True)
    result = sg.bodygrep_query(tmp_path, "ABSENT", 1)
    assert result["result_state"] == "incomplete"
    assert "scan stopped at the scan cap after 5 files" in result["hint"]
    assert "0 oversized" not in result["hint"]
    assert "oversized" not in result["hint"]
