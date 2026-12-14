"""Module size ceiling refusal ahead of the accept's slow stages (NF-2026-02642).

An accept takes minutes on the host stage and the neighbour tests, yet one accept
was refused late by a check that takes seconds: a module over the line ceiling
(``neighbour_tests_failed`` after 502 s, the only red test
``tests/test_module_size_ratchet.py``). This refuses such a merged tree at once with
the unchanged refusal. It never claims coverage: the ratchet test always stays in
the neighbour run.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Sequence

#: The test the in-process ceiling check stands in for.
RATCHET_TEST = "tests/test_module_size_ratchet.py"


def _is_ratchet_entry(entry: str) -> bool:
    return entry == RATCHET_TEST or entry.startswith(RATCHET_TEST + "::")


def refuse_oversized_modules(tree: Any, changed: Sequence[str], selection: Any) -> None:
    """Refuse a merged tree with a module over the ceiling, as the neighbour stage would.

    Only a selection that runs the ratchet test is checked, so no tree that is
    accepted today is refused. The ceiling and the line count are the ones
    ``module_size_ratchet_blockers`` reads from the merged tree's own ratchet
    test; a module it cannot read refuses as well (unknown is never green). The
    refusal is ``neighbour_tests_failed:`` naming the ratchet test with the
    measured excess as its first failure. A pass returns nothing: it claims no
    coverage, and the ratchet test always stays in the neighbour run.
    """
    ratchet_tests = [str(test) for test in selection.tests if _is_ratchet_entry(str(test))]
    if not ratchet_tests:
        return
    from . import accept_neighbour_tests
    from .process_launcher_accept_review import module_size_ratchet_blockers

    blockers = module_size_ratchet_blockers(Path(tree), Path(tree), changed)
    if blockers:
        raise accept_neighbour_tests._refusal(
            ratchet_tests,
            [],
            "; ".join(str(blocker["error"]) for blocker in blockers)[:400],
            tree=str(tree),
        )
