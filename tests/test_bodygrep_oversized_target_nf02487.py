"""NF-2026-02487: an explicitly targeted file larger than scan_byte_cap is searched.

``bodygrep`` used to skip every file above ``scan_byte_cap`` even when the
caller's ``target`` named exactly that file, so a 714 MB disassembly answered
"0 matches" for text it contained. A single named file is now streamed line by
line in bounded memory; the cap keeps bounding the reply, a per-call ceiling
bounds the scan, and ``next_cursor`` resumes at a byte offset inside the file.
An unscoped walk still skips and names such a file (NF-2026-00567).

``scan_byte_cap`` is ``max(1 MiB, budget * 256 KiB)``, so budget 1 gives a 1 MiB
cap and the ~3 MB fixture is "oversized" without patching anything.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

_SRC = Path(__file__).resolve().parents[1] / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from aiworkhub import source_graph as sg  # noqa: E402
from aiworkhub.repository_state import bootstrap_repository  # noqa: E402

_NEEDLE = "nf02487needleliteral"
_TARGET = "data/big.jsonl"
_LINES = 50000
_NEEDLE_LINES = (5, 25000, _LINES)


@pytest.fixture(scope="module")
def repo_with_oversized_file(tmp_path_factory) -> Path:
    repo = tmp_path_factory.mktemp("bodygrep02487") / "repo"
    repo.mkdir()
    bootstrap_repository(repo, repo_name="bodygrep")
    lines = [f'{{"filler":"{i:06d}-{"x" * 48}"}}\n' for i in range(1, _LINES + 1)]
    for number in _NEEDLE_LINES:
        lines[number - 1] = f'{{"note":"{_NEEDLE}-{number}"}}\n'
    big = repo / "data" / "big.jsonl"
    big.parent.mkdir(parents=True, exist_ok=True)
    big.write_text("".join(lines), encoding="utf-8")
    (repo / "src").mkdir()
    (repo / "src" / "small.py").write_text("x = 1\n", encoding="utf-8")
    sg.build_index(repo, incremental=False)
    return repo


def _page_all(repo: Path, term: str, **kwargs) -> tuple[list[dict], list[dict]]:
    rows: list[dict] = []
    pages: list[dict] = []
    cursor = None
    while True:
        page = sg.bodygrep_query(
            repo, term, budget=1, target=_TARGET, cursor=cursor, **kwargs,
        )
        pages.append(page)
        rows.extend(page["matches"])
        cursor = page["next_cursor"]
        if not cursor:
            return rows, pages
        assert len(pages) < 60, "paging did not terminate"


def test_fixture_file_is_larger_than_the_cap(repo_with_oversized_file):
    size = (repo_with_oversized_file / _TARGET).stat().st_size
    first = sg.bodygrep_query(repo_with_oversized_file, _NEEDLE, budget=1, target=_TARGET)
    assert size > first["scan_byte_cap"]


def test_targeted_bodygrep_finds_every_needle_across_pages(repo_with_oversized_file):
    rows, pages = _page_all(repo_with_oversized_file, _NEEDLE)
    assert [row["line_start"] for row in rows] == list(_NEEDLE_LINES)
    assert all(row["file_path"] == _TARGET for row in rows)
    assert all(f"{_NEEDLE}-{row['line_start']}" in row["signature"] for row in rows)
    assert all(page["oversized_files_skipped"] == 0 for page in pages)
    # The first page is a real hit, never the old confident zero.
    assert pages[0]["matches"]


def test_paging_resumes_inside_the_file_without_repeats(repo_with_oversized_file):
    root = repo_with_oversized_file
    size = (root / _TARGET).stat().st_size
    first = sg.bodygrep_query(root, _NEEDLE, budget=1, target=_TARGET)
    assert first["matches"][0]["line_start"] == 5
    cursor = first["next_cursor"]
    assert cursor
    # The cursor carries a byte offset and line count past line 5.
    assert len(cursor.split("-")) == 5
    second = sg.bodygrep_query(root, _NEEDLE, budget=1, target=_TARGET, cursor=cursor)
    assert [row["line_start"] for row in second["matches"]] == [25000]
    # It continued from the offset: it did not re-read the first lines again.
    assert second["bytes_scanned"] < size * 0.75
    third = sg.bodygrep_query(
        root, _NEEDLE, budget=1, target=_TARGET, cursor=second["next_cursor"],
    )
    assert [row["line_start"] for row in third["matches"]] == [_LINES]
    last = sg.bodygrep_query(
        root, _NEEDLE, budget=1, target=_TARGET, cursor=third["next_cursor"],
    )
    assert last["matches"] == []
    assert last["next_cursor"] is None
    assert last["scan_truncated"] is False


def test_old_three_field_cursor_still_decodes(repo_with_oversized_file):
    root = repo_with_oversized_file
    old = sg._encode_bodygrep_cursor(
        _TARGET, 5, term=_NEEDLE, target=_TARGET, budget=1,
    )
    assert len(old.split("-")) == 3
    assert sg._decode_bodygrep_cursor(
        old, term=_NEEDLE, target=_TARGET, budget=1,
    ) == (_TARGET, 5)
    page = sg.bodygrep_query(root, _NEEDLE, budget=1, target=_TARGET, cursor=old)
    assert [row["line_start"] for row in page["matches"]] == [25000]
    with pytest.raises(sg.SourceGraphError):
        sg._decode_bodygrep_cursor(
            old + "-1-x", term=_NEEDLE, target=_TARGET, budget=1,
        )


def test_unscoped_walk_still_skips_and_names_the_file(repo_with_oversized_file):
    result = sg.bodygrep_query(repo_with_oversized_file, _NEEDLE, budget=1)
    assert result["oversized_files_skipped"] >= 1
    assert _TARGET in result["oversized_files"]
    # Named and incomplete: "not looked at" is never reported as "not present".
    assert result["result_state"] == "incomplete"
    directory = sg.bodygrep_query(repo_with_oversized_file, _NEEDLE, budget=1, target="data")
    assert directory["oversized_files_skipped"] == 1
    assert directory["oversized_files"] == [_TARGET]


def test_per_call_ceiling_ends_the_page_with_a_resumable_cursor(
    repo_with_oversized_file, monkeypatch,
):
    root = repo_with_oversized_file
    monkeypatch.setattr(sg, "_BODYGREP_STREAM_CEILING_BYTES", 256 * 1024)
    # A literal that is only in the last line: no page may answer a confident zero.
    term = f"{_NEEDLE}-{_LINES}"
    page = sg._bodygrep_query_page(root, term, 1, target=_TARGET)
    assert page["matches"] == []
    assert page["scan_truncated"] is True
    assert page["next_cursor"]
    assert 256 * 1024 <= page["bytes_scanned"] < 256 * 1024 + 4096
    found: list[int] = []
    cursor = page["next_cursor"]
    pages = 1
    while cursor and pages < 40:
        page = sg._bodygrep_query_page(root, term, 1, target=_TARGET, cursor=cursor)
        found.extend(row["line_start"] for row in page["matches"])
        cursor = page["next_cursor"]
        pages += 1
    assert found == [_LINES]
    assert page["scan_truncated"] is False
    assert pages > 3


def test_token_and_file_degrades_to_token_and_line_and_says_so(repo_with_oversized_file):
    page = sg.bodygrep_query(
        repo_with_oversized_file, f"{_NEEDLE} note", budget=4, target=_TARGET,
        match_kind="token_and_file",
    )
    assert page["match_semantics"].startswith("all_tokens_on_one_line")
    assert "degraded" in page["match_semantics"]
    assert [row["line_start"] for row in page["matches"]] == list(_NEEDLE_LINES)
