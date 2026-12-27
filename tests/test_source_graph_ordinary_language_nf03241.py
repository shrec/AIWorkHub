"""NF-2026-03241: ordinary-language Source Graph queries rank source before tests.

A sentence used to give every token -- stop words included -- a prefix star, so
``"a"*`` matched most of the index and test files repeating the words filled the
top results.  The shared helper in ``source_graph_ext`` now drops a fixed stop
word set, stars only tokens of four or more characters and demotes test and
scratch paths (a penalty, never a filter) unless the query itself names tests.
"""

from __future__ import annotations

import json
import re
import sqlite3
from pathlib import Path

import pytest

from aiworkhub import repository_state
from aiworkhub import source_graph
from aiworkhub import source_graph_ext as sgx
from aiworkhub import source_graph_partition as sgp
from aiworkhub import storage_registry

ROOT = Path(__file__).resolve().parents[1]
SRC_FILE = "src/aiworkhub/query_builder.py"
TEST_FILE = "tests/test_query_builder.py"
ORDINARY = "how is the retrieval query builder used"
ORDINARY_AND = "how is the retrieval query builder"


def _previous_expression(term: str, operator: str) -> str:
    """The expression ``_fts_terms`` built before NF-2026-03241 (every token starred)."""

    return f" {operator} ".join(
        f'"{token.replace(chr(34), chr(34) * 2)}"*' for token in source_graph._query_tokens(term)
    )


def _insert(conn: sqlite3.Connection, path: str, kind: str, name: str, qualname: str,
            signature: str) -> None:
    cursor = conn.execute(
        "INSERT INTO entities(file_path, kind, name, qualname, line_start, line_end, "
        "signature, evidence_label, extractor, confidence, source_hash, build_revision) "
        "VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
        (path, kind, name, qualname, 1, 2, signature, "EXTRACTED", "python_ast.v1",
         1.0, "hash", "revision"),
    )
    conn.execute(
        "INSERT INTO entities_fts(name, qualname, signature, file_path, entity_id) "
        "VALUES(?,?,?,?,?)",
        (name, qualname, signature, path, int(cursor.lastrowid)),
    )


def _graph() -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.executescript(source_graph.SCHEMA)
    for index in range(60):
        path = f"src/aiworkhub/unrelated_{index}.py"
        _insert(conn, path, "function", f"unrelated_symbol_{index}",
                f"{path}.unrelated_symbol_{index}", f"def unrelated_symbol_{index}()")
    _insert(conn, SRC_FILE, "file", "query_builder.py", SRC_FILE, "")
    _insert(conn, TEST_FILE, "file", "test_query_builder.py", TEST_FILE, "")
    # The same symbol name on both sides (a test helper repeating the words); the
    # source signature is longer, so bm25 alone slightly prefers the test file.
    _insert(conn, SRC_FILE, "function", "retrieval_query_builder",
            f"{SRC_FILE}.retrieval_query_builder",
            "def retrieval_query_builder(text, options, context, flags)")
    _insert(conn, TEST_FILE, "function", "retrieval_query_builder",
            f"{TEST_FILE}.retrieval_query_builder", "def retrieval_query_builder()")
    return conn


def _paths(conn: sqlite3.Connection, term: str) -> list[str]:
    return [row["file_path"] for row in source_graph.find(conn, term, limit=10)]


def test_expression_has_no_stop_word_and_no_short_prefix_star() -> None:
    for operator in ("OR", "AND"):
        expression = source_graph._fts_terms(
            "how does the retrieval query get built in a sentence", operator=operator
        )
        terms = re.findall(r'"([^"]*)"(\*?)', expression)
        assert terms, expression
        for token, star in terms:
            assert token not in sgx.FTS_STOP_WORDS, expression
            assert (star == "*") == (len(token) >= 4), expression
        assert [token for token, _ in terms] == [
            "retrieval", "query", "get", "built", "sentence",
        ]


def test_stop_word_only_and_short_only_queries_keep_the_previous_expression() -> None:
    for term in ("the of and", "how is it", "ab cd", "db io", "to db"):
        for operator in ("OR", "AND"):
            assert source_graph._fts_terms(term, operator=operator) == _previous_expression(
                term, operator
            )


def test_short_non_stop_token_next_to_a_long_one_is_unstarred() -> None:
    assert source_graph._fts_terms("get cost ledger", operator="AND") == (
        '"get" AND "cost"* AND "ledger"*'
    )


def test_identifier_words_keep_the_previous_expression() -> None:
    # Stop words and short parts inside a symbol or path are identifier text, not
    # language: ``only_in_a`` must stay a precise AND, never broaden to ``only*``.
    for term in ("only_in_a", "getCostLedger", "src/aiworkhub/is_it.py", "Mod::to_db"):
        for operator in ("OR", "AND"):
            assert source_graph._fts_terms(term, operator=operator) == _previous_expression(
                term, operator
            )
    assert source_graph._fts_terms("is only_in_a done.", operator="AND") == (
        '"only"* AND "in"* AND "a"* AND "done"*'
    )
    # A sentence's trailing period does not turn language words into an identifier.
    assert source_graph._fts_terms("the retrieval query.", operator="OR") == (
        '"retrieval"* OR "query"*'
    )


def test_ordinary_query_ranks_source_before_test_file_repeating_the_words(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    conn = _graph()
    try:
        for term in (ORDINARY, ORDINARY_AND):
            with monkeypatch.context() as ctx:
                ctx.setattr(sgx, "TEST_PATH_BM25_PENALTY", 0.0)
                baseline = _paths(conn, term)
            assert baseline[0] == TEST_FILE, (term, baseline)  # the fixture is a real trap
            penalised = _paths(conn, term)
            assert penalised[0] == SRC_FILE, (term, penalised)
            assert TEST_FILE in penalised  # a penalty, never a filter
    finally:
        conn.close()


def test_query_naming_tests_gets_no_penalty(monkeypatch: pytest.MonkeyPatch) -> None:
    conn = _graph()
    try:
        for term in (
            "how is the test retrieval query builder used",
            "tests for the retrieval query builder",
            "retrieval query builder spec",
        ):
            default = _paths(conn, term)
            with monkeypatch.context() as ctx:
                ctx.setattr(sgx, "TEST_PATH_BM25_PENALTY", 50.0)
                huge = _paths(conn, term)
            assert default == huge, term
        assert _paths(conn, "how is the test retrieval query builder used")[0] == TEST_FILE
        assert sgx.query_names_tests(source_graph._query_tokens("tests/test_query_builder.py"))
        assert not sgx.query_names_tests(source_graph._query_tokens("latest contest"))
    finally:
        conn.close()


def test_stop_word_and_short_token_queries_still_answer() -> None:
    conn = _graph()
    try:
        assert _paths(conn, "the of and") == []  # nothing indexed starts with them
        assert _paths(conn, "retrieval") != []
        assert _paths(conn, "the retrieval") != []
    finally:
        conn.close()


def test_identifier_and_file_name_queries_keep_their_first_result() -> None:
    conn = _graph()
    try:
        assert _paths(conn, "retrieval_query_builder")[0] == SRC_FILE
        assert _paths(conn, "retrievalQueryBuilder")[0] == SRC_FILE
        assert _paths(conn, "query_builder.py")[0] == SRC_FILE
        assert _paths(conn, SRC_FILE)[0] == SRC_FILE
        assert _paths(conn, TEST_FILE)[0] == TEST_FILE
        assert _paths(conn, "test_query_builder.py")[0] == TEST_FILE
    finally:
        conn.close()


def _partitioned_view(tmp_path: Path) -> sgp.ComposedView:
    repo = tmp_path / "repo"
    repo.mkdir()
    files = {
        "zsrc/shipping_rates.py": "def compute_shipping_rates():\n    return 1\n",
        "tests/test_shipping_rates.py": "def test_compute_shipping_rates():\n    return 1\n",
        "other.py": "def other_symbol():\n    return 1\n",
    }
    for rel, text in files.items():
        target = repo / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")
    repository_state.bootstrap_repository(repo)
    source_graph.build_index(repo, incremental=False)
    registry = storage_registry.load_storage_registry(repo.resolve())
    base_db = storage_registry.resolve_database_path(registry, "source_graph")
    (repo / "other.py").write_text("def other_changed():\n    return 2\n", encoding="utf-8")
    import hashlib

    digest = hashlib.sha256((repo / "other.py").read_bytes()).hexdigest()
    partition = tmp_path / "partition.sqlite"
    sgp.build_partition(
        repo, [{"path": "other.py", "sha256": digest}], partition, base_db_path=base_db,
    )
    return sgp.ComposedView.bind(base_db, [partition])


def test_partitioned_index_uses_the_shared_helper_and_keeps_identifier_first(
    tmp_path: Path,
) -> None:
    view = _partitioned_view(tmp_path)
    with view.open() as conn:
        assert sgp.is_composed(conn)
        ordinary = [row["file_path"] for row in source_graph.find(
            conn, "how are the shipping rates compute", limit=10)]
        named = [row["file_path"] for row in source_graph.find(
            conn, "the test shipping rates compute", limit=10)]
        identifier = [row["file_path"] for row in source_graph.find(
            conn, "compute_shipping_rates", limit=10)]
    assert ordinary[0] == "zsrc/shipping_rates.py", ordinary
    assert "tests/test_shipping_rates.py" in ordinary  # demoted, never dropped
    assert named[0] == "tests/test_shipping_rates.py", named
    assert identifier[0] == "zsrc/shipping_rates.py", identifier


def test_composed_find_builds_expressions_only_through_the_shared_helper() -> None:
    import inspect

    body = inspect.getsource(sgp.composed_find)
    assert "sg._fts_terms(" in body
    assert "FTS_STOP_WORDS" not in body


def test_retrieval_eval_registry_has_ordinary_language_cases() -> None:
    document = json.loads(
        (ROOT / ".aiworkhub" / "source-graph-retrieval-eval.json").read_text(encoding="utf-8")
    )
    cases = document["cases"]
    ordinary = [case for case in cases if str(case["id"]).startswith("ordinary-")]
    assert 6 <= len(ordinary) <= 10
    ids = [case["id"] for case in cases]
    assert len(ids) == len(set(ids))
    for case in cases:
        assert case["mode"] == "focus"
        assert case["query"].strip()
        assert isinstance(case["k"], int) and 1 <= case["k"] <= 64
        assert case["expected_paths"]
        for path in case["expected_paths"]:
            assert (ROOT / path).is_file(), path
    for case in ordinary:
        tokens = source_graph._query_tokens(case["query"])
        assert any(token in sgx.FTS_STOP_WORDS for token in tokens) or " " in case["query"]
        assert " " in case["query"].strip()
        assert not any(sep in case["query"] for sep in ("_", "::", "/", "\\"))
        assert not re.search(r"[a-z0-9][A-Z]", case["query"])
