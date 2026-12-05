"""Source Graph ``symbols`` mode must bind its rows to the query tokens.

It used to compute metrics over every scoped row and label them
``scope="query_matches"`` whatever the query said. A bound query now returns
only the symbols it names; an unbound one says ``file_fallback`` instead.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from aiworkhub import source_graph as sg
from aiworkhub.repository_state import bootstrap_repository


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


@pytest.fixture(scope="module")
def repo(tmp_path_factory: pytest.TempPathFactory) -> Path:
    root = tmp_path_factory.mktemp("symbols_query_truth") / "repo"
    root.mkdir()
    bootstrap_repository(root, repo_name="symbols_query_truth")
    _write(root / "pkg" / "x.py", (
        "def FooAlpha(card):\n"
        "    return card\n"
        "\n"
        "\n"
        "def BarBeta(card):\n"
        "    return FooAlpha(card)\n"
    ))
    _write(root / "pkg" / "y.py", (
        "def QuxOne():\n"
        "    return 1\n"
        "\n"
        "\n"
        "def QuxTwo():\n"
        "    return 2\n"
    ))
    sg.build_index(root, incremental=False)
    return root


def _symbols(repo: Path, query: str, *, target: str | None = "pkg") -> dict:
    return sg.analytics_query(repo, "symbols", query, 64, target=target)


def _names(payload: dict) -> set[str]:
    return {str(row.get("name") or "") for row in payload["symbols"]}


def test_two_identifier_query_returns_only_the_named_symbols(repo: Path) -> None:
    payload = _symbols(repo, "FooAlpha BarBeta")

    assert payload["scope"] == "query_matches"
    assert _names(payload) == {"FooAlpha", "BarBeta"}
    assert payload["query_match_count"] == 2


def test_prefix_binds_only_when_no_exact_match(repo: Path) -> None:
    payload = _symbols(repo, "Qux")
    assert payload["scope"] == "query_matches"
    assert _names(payload) == {"QuxOne", "QuxTwo"}

    # ``FooAlpha`` has an exact hit, so the prefix rule must not widen it.
    assert _names(_symbols(repo, "FooAlpha")) == {"FooAlpha"}


def test_unmatched_query_is_labelled_file_fallback(repo: Path) -> None:
    payload = _symbols(repo, "NoSuchSymbolAnywhere")

    assert payload["scope"] == "file_fallback"
    assert payload["scope"] != "query_matches"
    # A fallback binds nothing: the count is absent (never a positive number).
    assert payload.get("query_match_count", 0) == 0
    assert payload["symbols"]


def test_calls_mode_binding_is_unchanged(repo: Path) -> None:
    payload = sg.analytics_query(repo, "calls", "FooAlpha", 64, target="pkg/x.py")

    assert payload["scope"] == "query_symbol_matches"
    assert payload["query_symbol"]["resolution"] == "exact_symbol_match"
