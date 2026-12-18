"""NF-2026-02836: a zero-hit literal bodygrep query that looks like a regex names ``re:``."""

from __future__ import annotations

import inspect
from pathlib import Path

import pytest

from aiworkhub import server
from aiworkhub import source_graph as sg
from aiworkhub import worker_ai_tools_mcp as w
from aiworkhub.repository_state import bootstrap_repository

HINT = "prefix it with re:"


@pytest.fixture(scope="module")
def hint_repo(tmp_path_factory) -> Path:
    repo = tmp_path_factory.mktemp("bodygrep_regex_hint_nf02836") / "repo"
    repo.mkdir()
    bootstrap_repository(repo, repo_name="bodygrep_regex_hint_nf02836")
    pkg = repo / "pkg"
    pkg.mkdir()
    (pkg / "mod.py").write_text("alpha = 1\nbeta = 2\n", encoding="utf-8")
    sg.build_index(repo, incremental=False)
    sg._bodygrep_cache_clear()
    return repo


def test_zero_hit_literal_alternation_carries_the_re_prefix_hint(hint_repo):
    result = sg.bodygrep_query(hint_repo, "nosuch|nothere", 64, target="pkg")
    assert result["matches"] == []
    assert HINT in result["hint"]
    assert sg.BODYGREP_REGEX_PREFIX_HINT == result["hint"]


@pytest.mark.parametrize("term", ["a.*b", "a.+b", "x\\d", "x\\w", "x\\s", "x\\b", "(?i)x"])
def test_each_regex_marker_triggers_the_hint(term):
    assert sg._bodygrep_term_looks_like_regex(term)


def test_plain_zero_hit_literal_has_no_hint(hint_repo):
    result = sg.bodygrep_query(hint_repo, "nosuchname", 64, target="pkg")
    assert result["matches"] == []
    assert "hint" not in result


def test_literal_with_hits_has_no_hint(hint_repo):
    result = sg.bodygrep_query(hint_repo, "alpha = 1", 64, target="pkg")
    assert result["matches"]
    assert "hint" not in result


def test_re_prefixed_query_has_no_hint(hint_repo):
    zero = sg.bodygrep_query(hint_repo, "re:nosuch|nothere", 64, target="pkg")
    assert zero["matches"] == []
    assert "hint" not in zero
    hit = sg.bodygrep_query(hint_repo, "re:alpha|beta", 64, target="pkg")
    assert hit["matches"]
    assert "hint" not in hit


def test_incomplete_scan_hint_and_re_hint_are_joined(hint_repo, monkeypatch):
    real = sg._bodygrep_query_page

    def truncated(repo_root, term, budget=64, **kwargs):
        page = real(repo_root, term, budget, **kwargs)
        page["scan_truncated"] = True
        return page

    monkeypatch.setattr(sg, "_bodygrep_query_page", truncated)
    monkeypatch.setattr(sg, "BODYGREP_EXTRA_PAGES", 0)
    result = sg.bodygrep_query(hint_repo, "nosuch|nothere", 64, target="pkg")
    assert result["result_state"] == "incomplete"
    assert "incomplete search" in result["hint"]
    assert "; " + sg.BODYGREP_REGEX_PREFIX_HINT in result["hint"]


def test_tool_docstrings_name_the_re_prefix_in_the_first_sentence():
    manager_doc = inspect.getdoc(server.aiworkhub_manager_source_graph_query)
    assert manager_doc.startswith("MANAGER CODE DISCOVERY: use first and continuously")
    assert "re:" in manager_doc.split("\n", 1)[0]
    source = inspect.getsource(w)
    marker = "def _source_graph_query(\n        mode: SourceGraphMode, query: str, budget: int = 64,"
    body = source.split(marker, 1)[1]
    first_doc_line = body.split('"""', 2)[1].split("\n", 1)[0]
    assert "re:" in first_doc_line
