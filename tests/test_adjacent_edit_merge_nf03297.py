"""An insert beside a line the other side edited is no conflict (NF-2026-03297)."""

from __future__ import annotations

import pytest

from aiworkhub.promotion_merge import _resolve_block


def _lines(text: str) -> list[bytes]:
    return text.encode().split()


@pytest.mark.parametrize(
    ("ours", "base", "theirs", "expected"),
    [
        pytest.param("a", "", "b", "a b", id="two-inserts"),
        # Work that already landed on the other side is not doubled.
        pytest.param("a", "", "a b", "a b", id="canonical-holds-part-of-the-insert"),
        pytest.param("a b", "", "b", "a b", id="canonical-holds-the-whole-insert"),
        pytest.param("a L", "L", "a b L", "a b L", id="same-line-added-by-both-sides"),
        pytest.param("x L y", "L", "L2", "x L2 y", id="canonical-added-around"),
        pytest.param("L2 M2", "L M", "x L M", "x L2 M2", id="candidate-added-before"),
        pytest.param("x L y", "L", "p L q", "x p L y q", id="both-added-around"),
        pytest.param("L1", "L", "L2", None, id="both-edited"),
        # Every kept line must be there, in one run.
        pytest.param("L x M", "L M", "L2 M", None, id="base-lines-split"),
        pytest.param("L x", "L M", "L2 M", None, id="one-base-line-dropped"),
        # Two closing braces: which one is the old one would be a guess.
        pytest.param("} g { }", "}", "stmt }", None, id="base-line-twice"),
        pytest.param("L x", "L", "", None, id="candidate-deleted"),
        pytest.param("", "L", "L x", None, id="canonical-deleted"),
        # An unchanged comma rule: both sides edited the old last element.
        pytest.param('"a", "A"', '"a"', '"a", "B"', None, id="json-trailing-comma"),
    ],
)
def test_one_conflict_block(ours, base, theirs, expected):
    resolved = _resolve_block(_lines(ours), _lines(base), _lines(theirs))
    assert resolved == (None if expected is None else _lines(expected))
