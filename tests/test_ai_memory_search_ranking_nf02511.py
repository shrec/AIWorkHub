"""NF-2026-02511: AI Memory search ranks with BM25, applies a relevance floor
and returns summary hits (full value only with ``full=True`` or via get)."""

from __future__ import annotations

import json
import sqlite3
import sys
from pathlib import Path

import pytest

SRC = Path(__file__).resolve().parents[1] / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from aiworkhub import (  # noqa: E402
    core,
    manager_ai_tools,
    manager_route_probe,
    server,
    task_store,
    worker_ai_tools_mcp as worker_tools,
)

# Nine non-stopword terms; the relevant record holds five of them, the long
# irrelevant record holds exactly one ("timeout").
NINE_WORD_QUERY = (
    "the invoice retry backoff for payment charges webhook signature timeout deadline"
)
RELEVANT_TERMS = ["invoice", "retry", "backoff", "payment", "charges"]
RELEVANT_VALUE = "invoice retry backoff for payment charges"
IRRELEVANT_VALUE = ("lorem ipsum dolor sit amet " * 290) + "timeout"


@pytest.fixture(autouse=True)
def _codex_chat_process_ancestry(monkeypatch):
    monkeypatch.setattr(manager_route_probe, "claude_ancestry_present", lambda: False)


def _manager_route(root: Path) -> dict:
    session_id = "019f5097-6dbe-7172-870a-945afc5f3bfa"
    return {
        "ok": True, "role": "manager", "provider": "codex", "repo": str(root),
        "manager_route": {
            "provider": "codex", "session_id": session_id, "thread_id": session_id,
        },
    }


def _seed_store(tmp_path, monkeypatch, *, relevant_value: str = RELEVANT_VALUE) -> None:
    root = tmp_path / "repo"
    root.mkdir()
    assert task_store.initialize_repository(root)["ok"]
    monkeypatch.setattr(core, "manager_bootstrap", lambda: _manager_route(root))
    monkeypatch.setattr(core, "writes_allowed", lambda: True)
    for index, (key, value) in enumerate(
        (("billing.policy", relevant_value), ("misc.notes", IRRELEVANT_VALUE))
    ):
        written = manager_ai_tools.ai_memory_write(
            action="remember", key=key, value=value, tags="nf02511", scope="project",
            idempotency_key=f"memory:manager:nf02511:{index:04d}", provenance="test",
        )
        assert written["ok"] is True


def _results(reply: dict) -> list[dict]:
    assert reply["ok"] is True
    return json.loads(reply["content"])["results"]


def test_nine_word_query_returns_only_the_relevant_record_as_a_small_summary(tmp_path, monkeypatch):
    _seed_store(tmp_path, monkeypatch)

    # The long record IS a candidate for a one-word query: the floor, not the
    # index, is what keeps it out of the nine-word answer.
    single = _results(manager_ai_tools.ai_memory_search(query="timeout", limit=8))
    assert [hit["key"] for hit in single] == ["misc.notes"]

    hits = _results(manager_ai_tools.ai_memory_search(query=NINE_WORD_QUERY, limit=8))

    assert [hit["key"] for hit in hits] == ["billing.policy"]
    hit = hits[0]
    assert hit["matched_terms"] == RELEVANT_TERMS
    assert set(hit) == {
        "key", "score", "matched_terms", "updated_at", "summary", "value", "value_truncated",
    }
    assert isinstance(hit["score"], float)
    assert hit["summary"] == RELEVANT_VALUE
    assert hit["value"] == RELEVANT_VALUE
    assert hit["value_truncated"] is False
    assert len(json.dumps(hit, ensure_ascii=False).encode("utf-8")) < 600


def test_long_value_hit_carries_a_summary_of_at_most_400_chars(tmp_path, monkeypatch):
    long_value = (RELEVANT_VALUE + " " + "filler " * 300).strip()  # the store strips
    _seed_store(tmp_path, monkeypatch, relevant_value=long_value)

    hit = _results(manager_ai_tools.ai_memory_search(query=NINE_WORD_QUERY, limit=8))[0]

    # ``value`` stays on every row for existing consumers but is bounded.
    assert hit["value_truncated"] is True
    assert len(hit["value"]) <= 400
    assert hit["value"].startswith(RELEVANT_VALUE)
    assert len(hit["summary"]) <= 400
    assert hit["summary"].startswith(RELEVANT_VALUE)
    assert len(json.dumps(hit, ensure_ascii=False).encode("utf-8")) < 1200


def test_full_true_returns_the_full_value_and_get_still_returns_it(tmp_path, monkeypatch):
    long_value = (RELEVANT_VALUE + " " + "filler " * 300).strip()  # the store strips
    _seed_store(tmp_path, monkeypatch, relevant_value=long_value)

    # Worker-side tool: full is a native argument.
    ctx, _manager = manager_ai_tools._manager_context()
    worker_hit = _results(
        worker_tools.ai_memory_search(ctx, query=NINE_WORD_QUERY, limit=8, full=True)
    )[0]
    assert worker_hit["value"] == long_value

    # Manager MCP tool: full fills each summary hit from the exact get.
    tool = server.aiworkhub_manager_ai_memory_search
    call = getattr(tool, "fn", tool)
    reply = call(query=NINE_WORD_QUERY, limit=8, full=True)
    manager_hits = _results(reply)
    assert [hit["key"] for hit in manager_hits] == ["billing.policy"]
    assert manager_hits[0]["value"] == long_value
    assert manager_hits[0]["summary"] != long_value
    assert reply["hit_count"] == 1
    assert reply["bytes"] == len(reply["content"].encode("utf-8"))

    default_hit = _results(call(query=NINE_WORD_QUERY, limit=8))[0]
    assert default_hit["value"] != long_value
    assert default_hit["value_truncated"] is True
    assert manager_hits[0]["value_truncated"] is False

    exact = manager_ai_tools.ai_memory_get(key="billing.policy")
    assert json.loads(exact["content"])["memory"]["value"] == long_value


@pytest.mark.parametrize(
    "query", ["zebra unicorn quasar nebula", "the and of to", "zebra", "!!! ???"],
)
def test_zero_hit_query_is_ok_with_an_empty_list(tmp_path, monkeypatch, query):
    _seed_store(tmp_path, monkeypatch)

    reply = manager_ai_tools.ai_memory_search(query=query, limit=8)

    assert reply["ok"] is True
    assert reply["hit_count"] == 0
    assert _results(reply) == []


def test_relevance_floor_is_min_three_or_ceil_a_third_of_the_terms():
    floor = worker_tools._memory_search_floor
    assert [floor(n) for n in (1, 2, 3, 4, 6, 7, 9, 32)] == [1, 1, 1, 2, 2, 3, 3, 3]


def test_terms_drop_stopwords_duplicates_and_underscores():
    assert worker_tools._memory_search_terms("The Retry, the retry of foo_bar!") == [
        "retry", "foo", "bar",
    ]


def _rows(*records: tuple[str, str]) -> list[sqlite3.Row]:
    con = sqlite3.connect(":memory:")
    con.row_factory = sqlite3.Row
    try:
        con.execute("CREATE TABLE m(key TEXT, value TEXT, tags TEXT, scope TEXT, updated_at TEXT)")
        con.executemany("INSERT INTO m VALUES(?, ?, '', '', NULL)", records)
        return con.execute("SELECT * FROM m").fetchall()
    finally:
        con.close()


def test_python_bm25_fallback_ranks_the_focused_record_first_and_floor_applies():
    rows = _rows(
        ("billing.policy", RELEVANT_VALUE),
        ("misc.notes", IRRELEVANT_VALUE),
        ("callback.note", "callback gate passed"),
    )
    terms = worker_tools._memory_search_terms(NINE_WORD_QUERY)

    scores = worker_tools._python_bm25_scores(rows, terms)
    assert scores[0] > scores[1] > 0.0
    assert worker_tools._python_bm25_scores([], terms) == []

    hits = worker_tools._ranked_memory_hits(rows, scores, terms, limit=8, full=False)
    assert [hit["key"] for hit in hits] == ["billing.policy"]


def test_matched_terms_are_whole_words_not_substrings():
    rows = _rows(("callback.note", "callback gate passed"))
    terms = ["call", "gate"]

    hits = worker_tools._ranked_memory_hits(rows, [1.0], terms, limit=8, full=False)

    assert [hit["matched_terms"] for hit in hits] == [["gate"]]
