"""NF-2026-02508: bodygrep regex mode.

A bodygrep query starting with ``re:`` (not quote-wrapped) is a per-line
regular expression with line numbers. A pattern that cannot compile, is too
long, or nests unbounded quantifiers is refused by name (never searched as a
literal); a file whose match outlives its wall-clock deadline is killed with
its matcher process, named in ``regex_files_skipped`` and forces
``result_state`` incomplete. A targeted regex scan runs to the end of its
target; an unscoped one pages with a cursor bound to ``\x00regex:<pattern>``.
"""

from __future__ import annotations

import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from aiworkhub import source_graph as sg
from aiworkhub import source_graph_bodygrep_regex as sgregex
from aiworkhub import worker_ai_tools_mcp as w
from aiworkhub.repository_state import bootstrap_repository
from conftest import wall_clock_scale

CALL_PATTERN = 're:CallSelect\\("[a-z_]+"'
BIG_FILES = 3000
BIG_BUDGET = 8  # scan_file_cap 256 < BIG_FILES


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _hits(result: dict) -> list[tuple[str, int]]:
    return [(row["file_path"], row["line_start"]) for row in result["matches"]]


@pytest.fixture(scope="module")
def regex_repo(tmp_path_factory) -> Path:
    repo = tmp_path_factory.mktemp("bodygrep_regex_nf02508") / "repo"
    repo.mkdir()
    bootstrap_repository(repo, repo_name="bodygrep_regex_nf02508")
    _write(
        repo / "pkg" / "calls.py",
        "def run(db, name):\n"
        '    CallSelect("orders")\n'
        "    CallSelect(name)\n"
        '    return CallSelect("rs_amount")\n',
    )
    _write(
        repo / "pkg" / "more.py",
        '# header\nX = 1\nCallSelect("users")\n',
    )
    _write(
        repo / "pkg" / "amounts.py",
        "RsAmount = 1\ntotal = RSAMOUNT + 2\nother = 3\n",
    )
    _write(
        repo / "pkg" / "quoted.py",
        'TEXT = "re:abc"\nPLAIN = "abc only"\n',
    )
    _write(repo / "redos" / "big.py", "# " + "a" * 50000 + "!\n")
    sg.build_index(repo, incremental=False)
    sg._bodygrep_cache_clear()
    return repo


@pytest.fixture(scope="module")
def big_repo(tmp_path_factory) -> Path:
    repo = tmp_path_factory.mktemp("bodygrep_regex_big_nf02508") / "repo"
    repo.mkdir()
    bootstrap_repository(repo, repo_name="bodygrep_regex_big_nf02508")
    for index in range(BIG_FILES - 1):
        _write(repo / "big" / f"f{index:04d}.py", f"X = {index}\n")
    _write(repo / "big" / f"f{BIG_FILES - 1:04d}.py", 'CallSelect("late")\n')
    sg.build_index(repo, incremental=False)
    sg._bodygrep_cache_clear()
    return repo


def test_matcher_line_numbering_is_the_literal_scans_numbering():
    # The matcher process numbers lines with str.splitlines(); the literal scan
    # uses _iter_splitlines, whose contract is "exactly str.splitlines()".
    text = "a\r\nb\rc\nd\x0be\x0cf\x1cg h i\x85j\n\nk"
    assert list(sg._iter_splitlines(text)) == text.splitlines()


def test_regex_finds_every_call_with_lines_and_skips_the_variable_call(regex_repo):
    result = sg.bodygrep_query(regex_repo, CALL_PATTERN, 64, target="pkg")
    assert _hits(result) == [
        ("pkg/calls.py", 2),
        ("pkg/calls.py", 4),
        ("pkg/more.py", 3),
    ]
    assert result["match_kind"] == "regex"
    assert result["match_semantics"] == "regex"
    assert result["result_state"] == "complete"
    assert result["regex_files_skipped"] == []
    assert all(row["match_kind"] == "regex" for row in result["matches"])
    assert result["matches"][0]["signature"] == 'CallSelect("orders")'


def test_unscoped_regex_with_literal_prefilter_keeps_every_match(regex_repo):
    # The required literal 'CallSelect("' may prune files through the literal
    # index; it must never drop a file that matches.
    result = sg.bodygrep_query(regex_repo, CALL_PATTERN, 64)
    assert sorted(_hits(result)) == [
        ("pkg/calls.py", 2),
        ("pkg/calls.py", 4),
        ("pkg/more.py", 3),
    ]
    assert result["regex_required_literal"] == 'CallSelect("'


def test_case_insensitive_regex_matches_both_spellings(regex_repo):
    result = sg.bodygrep_query(regex_repo, "re:(?i)rsamount", 64, target="pkg")
    assert _hits(result) == [("pkg/amounts.py", 1), ("pkg/amounts.py", 2)]
    assert result["match_kind"] == "regex"
    # A case-insensitive pattern proves no case-sensitive literal.
    assert "regex_required_literal" not in result


def test_quoted_re_prefix_stays_a_literal_search(regex_repo):
    literal = sg.bodygrep_query(regex_repo, '"re:abc"', 64, target="pkg")
    assert _hits(literal) == [("pkg/quoted.py", 1)]
    assert "match_kind" not in literal
    assert literal["match_semantics"] == "exact_phrase"
    assert literal["query_unquoted"] is True
    # The unquoted form is a pattern: "abc" also matches the second line.
    regex = sg.bodygrep_query(regex_repo, "re:abc", 64, target="pkg")
    assert _hits(regex) == [("pkg/quoted.py", 1), ("pkg/quoted.py", 2)]
    assert sg.bodygrep_regex_pattern('"re:abc"') is None
    assert sg.bodygrep_regex_pattern("re:abc") == "abc"


def test_invalid_and_oversized_patterns_are_refused_by_name(regex_repo):
    with pytest.raises(sg.SourceGraphError, match="bodygrep_regex_invalid"):
        sg.bodygrep_query(regex_repo, "re:(", 64, target="pkg")
    with pytest.raises(sg.SourceGraphError, match="bodygrep_regex_invalid"):
        sg.bodygrep_query(regex_repo, "re:", 64, target="pkg")
    with pytest.raises(sg.SourceGraphError, match="bodygrep_regex_too_long"):
        sg.bodygrep_query(regex_repo, "re:" + "a" * 513, 64, target="pkg")
    # Exactly the limit is accepted.
    result = sg.bodygrep_query(regex_repo, "re:" + "a" * 512, 64, target="pkg")
    assert result["matches"] == []


@pytest.mark.parametrize("pattern", ["(a+)+$", "(a*)*b", "(\\w+\\s?)*x", "(?:x|(y+))+z"])
def test_static_guard_refuses_nested_unbounded_quantifiers(regex_repo, pattern):
    with pytest.raises(sg.SourceGraphError, match="bodygrep_regex_nested_quantifier"):
        sg.bodygrep_query(regex_repo, "re:" + pattern, 64, target="pkg")


@pytest.mark.parametrize("pattern", ["(ab)+c", "a+b+", "(a{1,3})+", "x(?:y|z)*"])
def test_static_guard_allows_flat_or_bounded_quantifiers(pattern):
    assert sgregex._bodygrep_regex_compile(pattern).pattern == pattern


@pytest.mark.wall_clock_bound
def test_catastrophic_pattern_never_hangs(regex_repo):
    started = time.monotonic()
    try:
        result = sg.bodygrep_query(regex_repo, "re:(a+)+$", 64, target="redos")
    except sg.SourceGraphError as exc:
        assert "bodygrep_regex_nested_quantifier" in str(exc)
    else:
        assert result["regex_files_skipped"] == ["redos/big.py"]
        assert result["result_state"] == "incomplete"
    assert time.monotonic() - started < 5.0 * wall_clock_scale()


@pytest.mark.wall_clock_bound
def test_deadline_kills_a_file_the_guard_cannot_see(regex_repo, monkeypatch):
    # (a|aa)*$ has no nested unbounded quantifier yet backtracks exponentially
    # on a long run of "a" followed by "!": only the per-file deadline stops it.
    monkeypatch.setattr(sgregex, "BODYGREP_REGEX_FILE_DEADLINE_SECONDS", 1.0)
    started = time.monotonic()
    result = sg.bodygrep_query(regex_repo, "re:(a|aa)*$", 64, target="redos")
    elapsed = time.monotonic() - started
    assert result["matches"] == []
    assert result["regex_files_skipped"] == ["redos/big.py"]
    assert result["result_state"] == "incomplete"
    # A killed file is never counted as scanned with zero hits.
    assert result["files_scanned"] == 0
    assert "regex deadline" in result["hint"]
    assert elapsed < 60.0 * wall_clock_scale()


def test_zero_hit_regex_is_a_complete_zero(regex_repo):
    result = sg.bodygrep_query(regex_repo, "re:NoSuchName\\d+", 64, target="pkg")
    assert result["matches"] == []
    assert result["result_state"] == "complete"
    assert result["match_kind"] == "regex"
    assert result["next_cursor"] is None


def test_regex_on_an_unindexed_target_is_unsupported_not_complete(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    bootstrap_repository(repo, repo_name="bodygrep_regex_unsupported_nf02508")
    _write(repo / "pkg" / "calls.py", 'CallSelect("orders")\n')
    sg.build_index(repo, incremental=False)
    sg._bodygrep_cache_clear()
    # On disk, but nothing under it is indexed (written after the build).
    _write(repo / "notes" / "calls.py", 'CallSelect("orders")\n')
    result = sg.bodygrep_query(repo, CALL_PATTERN, 64, target="notes")
    assert result["result_state"] == sg.BODYGREP_UNSUPPORTED_TARGET_STATE
    assert result["matches"] == []
    assert result["files_scanned"] == 0
    # A re: query on an unindexed target is labelled regex, never literal.
    assert result["match_semantics"] == "regex"
    assert result["match_kind"] == "regex"


def test_targeted_regex_finishes_complete_past_the_file_cap(big_repo):
    result = sg.bodygrep_query(big_repo, CALL_PATTERN, BIG_BUDGET, target="big")
    assert result["scan_file_cap"] < BIG_FILES
    assert _hits(result) == [(f"big/f{BIG_FILES - 1:04d}.py", 1)]
    assert result["files_scanned"] == BIG_FILES
    assert result["next_cursor"] is None
    assert result["scan_truncated"] is False
    assert result["result_state"] == "complete"


def test_unscoped_regex_pages_with_a_regex_bound_cursor(big_repo, monkeypatch):
    monkeypatch.setattr(sg, "BODYGREP_LITERAL_INDEX_ENABLED", False)
    monkeypatch.setattr(sg, "BODYGREP_EXTRA_PAGES", 0)
    monkeypatch.setattr(sg, "BODYGREP_FILE_CACHE_MAX_FILE_BYTES", 0)
    sg._bodygrep_cache_clear()
    pattern = CALL_PATTERN[len("re:"):]
    page = sg.bodygrep_query(big_repo, CALL_PATTERN, BIG_BUDGET)
    assert page["matches"] == []
    assert page["scan_truncated"] is True
    assert page["result_state"] == "incomplete"
    cursor = page["next_cursor"]
    assert cursor
    # Bound to \x00regex:<pattern> (NUL can never occur in a query), the exact
    # tuple the decoder checks.
    assert sg._decode_bodygrep_cursor_position(
        cursor, term=f"\x00regex:{pattern}", target="", budget=BIG_BUDGET,
    )
    # Resuming under the same regex continues the walk.
    resumed = sg.bodygrep_query(big_repo, CALL_PATTERN, BIG_BUDGET, cursor=cursor)
    assert resumed["match_kind"] == "regex"
    # A regex cursor replayed under a literal query is refused ...
    with pytest.raises(sg.SourceGraphError, match="invalid_cursor"):
        sg.bodygrep_query(big_repo, pattern, BIG_BUDGET, cursor=cursor)
    # ... and a literal cursor replayed under the regex is refused too.
    literal = sg.bodygrep_query(big_repo, "X = ", BIG_BUDGET)
    assert literal["next_cursor"]
    with pytest.raises(sg.SourceGraphError, match="invalid_cursor"):
        sg.bodygrep_query(big_repo, "re:X = ", BIG_BUDGET, cursor=literal["next_cursor"])
    # The literal query spelled ``regex:<pattern>`` never resumes a regex cursor.
    with pytest.raises(sg.SourceGraphError, match="invalid_cursor"):
        sg.bodygrep_query(big_repo, f"regex:{pattern}", BIG_BUDGET, cursor=cursor)


def test_warm_cache_never_lifts_the_regex_file_cap(big_repo, monkeypatch):
    monkeypatch.setattr(sg, "BODYGREP_LITERAL_INDEX_ENABLED", False)
    monkeypatch.setattr(sg, "BODYGREP_EXTRA_PAGES", 0)
    # Every file looks cached: the regex matcher reads from disk anyway, so the
    # disk-file cap must still bound the page.
    monkeypatch.setattr(sg, "_bodygrep_cache_has", lambda *_args: True)
    page = sg.bodygrep_query(big_repo, CALL_PATTERN, BIG_BUDGET)
    assert page["scan_truncated"] is True
    assert page["files_scanned"] <= page["scan_file_cap"]
    assert page["next_cursor"]


def test_worker_zero_hit_fallback_never_tokenizes_a_regex(monkeypatch, tmp_path):
    kinds: list[str | None] = []

    def recorder(*_args, **kwargs):
        kinds.append(kwargs.get("match_kind"))
        return {"mode": "bodygrep", "matches": []}

    monkeypatch.setattr(sg, "bodygrep_query", recorder)
    ctx = SimpleNamespace(source_graph_targets=())
    zero = {"mode": "bodygrep", "matches": [], "result_state": "complete"}
    regex_result = w._source_graph_zero_hit_fallback(
        ctx, sg, tmp_path, mode="bodygrep", query='re:CallSelect\\("[a-z_]+" (?i)rs amount',
        scope=None, budget=8, unscoped_payload=zero,
    )
    assert regex_result is None
    assert kinds == []
    # Control: a whitespace literal phrase does reach the token fallback, so the
    # assertion above proves the regex skip rather than an inert recorder.
    w._source_graph_zero_hit_fallback(
        ctx, sg, tmp_path, mode="bodygrep", query="alpha beta",
        scope=None, budget=8, unscoped_payload=zero,
    )
    assert "token_and_line" in kinds
