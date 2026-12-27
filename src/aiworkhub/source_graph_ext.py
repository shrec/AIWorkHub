"""Ordinary-language query shaping for the Source Graph FTS finder (NF-2026-03241).

``source_graph.find`` and ``source_graph_partition.composed_find`` both build
their token expressions through :func:`fts_terms_expression` and rank test and
scratch paths through :func:`bm25_test_penalty_sql` / :func:`order_test_last_sql`,
so the plain and the partitioned index behave identically.  This module never
imports ``source_graph`` (it is imported by it).

Before this change every token of an ordinary sentence -- stop words included --
got a prefix star, so ``"a"*`` matched most of the index, bm25 scored all of it
and test files that repeat the same words filled the top results.
"""

from __future__ import annotations

import re
from typing import Callable, Sequence

_CAMEL_CASE = re.compile(r"[a-z0-9][A-Z]")
_EDGE_PUNCTUATION = ".,;:!?()[]{}\"'`"

# A small fixed English stop-word set. Words that double as identifier parts
# (get, set, not, all, any, new, run, use, if, else ...) are deliberately absent.
FTS_STOP_WORDS: frozenset[str] = frozenset({
    "a", "an", "and", "are", "as", "at", "be", "been", "being", "by", "can",
    "could", "did", "do", "does", "for", "from", "had", "has", "have", "how",
    "i", "in", "into", "is", "it", "its", "of", "on", "or", "our", "should",
    "so", "than", "that", "the", "their", "then", "there", "these", "this",
    "those", "to", "was", "were", "what", "when", "where", "which", "who",
    "why", "will", "with", "would", "you", "your",
})

# A prefix star only on tokens at least this long: ``"ab"*`` is a scan.
FTS_PREFIX_MIN_LENGTH = 4

# Query tokens that mean the caller is asking for tests/scratch: no penalty.
TEST_QUERY_TOKENS: frozenset[str] = frozenset({
    "test", "tests", "spec", "specs", "scratch",
})

# Added to a (negative, lower-is-better) bm25 score of a test or scratch path:
# a tie-break that makes a comparable source hit win, never a filter.
TEST_PATH_BM25_PENALTY = 3.0

_ESCAPE = "!"


def _quoted(token: str, *, prefix: bool) -> str:
    body = f'"{token.replace(chr(34), chr(34) * 2)}"'
    return f"{body}*" if prefix else body


def _is_identifier_word(word: str) -> bool:
    """A whitespace-separated word that is a symbol or path, not a language word.

    Edge punctuation (a sentence's trailing period or comma) does not make an
    ordinary word an identifier.
    """

    core = word.strip(_EDGE_PUNCTUATION)
    return bool(
        any(separator in core for separator in ("_", "::", ".", "/", "\\"))
        or _CAMEL_CASE.search(core)
    )


def fts_terms_expression(
    term: str, tokenize: Callable[[str], Sequence[str]], *, operator: str,
) -> str:
    """Build the AND or OR token expression of ``term`` (``tokenize`` splits a word).

    Language words lose stop words and get a prefix star only at
    ``FTS_PREFIX_MIN_LENGTH`` or more characters.  Tokens of an identifier or
    path word (``only_in_a``, ``getCostLedger``) keep the previous expression
    exactly, so an identifier never broadens into a partial match.  A query with
    no token of prefix length left (only stop words, or only short tokens) keeps
    the previous expression for the whole query -- every token prefix-starred --
    so it still answers what it answered before.
    """

    identifier: dict[str, bool] = {}
    for word in term.split():
        flag = _is_identifier_word(word)
        for token in tokenize(word):
            identifier[token] = identifier.get(token, False) or flag
    kept = [
        token for token, is_identifier in identifier.items()
        if is_identifier or token not in FTS_STOP_WORDS
    ]
    if not any(identifier[token] or len(token) >= FTS_PREFIX_MIN_LENGTH for token in kept):
        return f" {operator} ".join(_quoted(token, prefix=True) for token in identifier)
    return f" {operator} ".join(
        _quoted(token, prefix=identifier[token] or len(token) >= FTS_PREFIX_MIN_LENGTH)
        for token in kept
    )


def query_names_tests(tokens: Sequence[str]) -> bool:
    """True when the query itself asks for tests (a test word or a test path)."""

    return any(token in TEST_QUERY_TOKENS for token in tokens)


def path_is_test_sql(column: str) -> str:
    """SQL predicate: ``column`` is a test, spec or ``.scratch`` path."""

    esc = f" ESCAPE '{_ESCAPE}'"
    like = (
        f"{column} LIKE 'tests/%'", f"{column} LIKE '%/tests/%'",
        f"{column} LIKE 'test/%'", f"{column} LIKE '%/test/%'",
        f"{column} LIKE 'test{_ESCAPE}_%'{esc}",
        f"{column} LIKE '%/test{_ESCAPE}_%'{esc}",
        f"{column} LIKE '%{_ESCAPE}_test.%'{esc}",
        f"{column} LIKE '%.test.%'", f"{column} LIKE '%.spec.%'",
        f"{column} LIKE '.scratch/%'", f"{column} LIKE '%/.scratch/%'",
    )
    return "(" + " OR ".join(like) + ")"


def bm25_test_penalty_sql(column: str, tokens: Sequence[str]) -> str:
    """``+ <penalty>`` term for a bm25 ORDER BY; empty when the query names tests."""

    if query_names_tests(tokens):
        return ""
    return f" + CASE WHEN {path_is_test_sql(column)} THEN {TEST_PATH_BM25_PENALTY!r} ELSE 0.0 END"


def order_test_last_sql(column: str, tokens: Sequence[str]) -> str:
    """ORDER BY key (with trailing comma) for finders that do not rank by bm25."""

    if query_names_tests(tokens):
        return ""
    return f"CASE WHEN {path_is_test_sql(column)} THEN 1 ELSE 0 END, "
