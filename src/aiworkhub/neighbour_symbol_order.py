"""NF-2026-03292: the order the reach tier is cut by under the development budget.

``neighbour_select._apply_dev_budget`` keeps the reach tier (direct importers and
referencing tests) in this order: a test file scores each changed name it holds as a
whole word, each name weighed 1 / (how many reach-tier test files hold that name), so a
name found in few files decides and a name found in many files weighs little. Ties keep
the selection order. Without both trees, or on any failure, the order is the selection
order: nothing here raises.
"""

from __future__ import annotations

import ast
import re
from concurrent.futures import ThreadPoolExecutor
from fractions import Fraction
from pathlib import Path
from typing import Sequence

_MODULE_LEVEL = "<module>"


def _symbol_dumps(path: Path) -> dict[str, str] | None:
    """``{symbol: AST dump}`` of one file; ``{}`` when it is absent, ``None`` when unusable."""
    from .process_launcher_promotion_guard import _top_level_symbol_dumps

    try:
        source = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return {}
    except (OSError, UnicodeError):
        return None
    try:
        return _top_level_symbol_dumps(ast.parse(source))
    except (SyntaxError, ValueError):
        return None


def changed_names(
    repo_root: Path, candidate_root: Path, production: Sequence[str]
) -> list[str] | None:
    """The bare names of the functions, methods and classes that differ, or ``None``.

    Added, modified and removed symbols all count; ``<module>`` does not. A class whose
    only difference lies inside a method is not named: the method is.
    """
    names: set[str] = set()
    for relative in production:
        base = _symbol_dumps(repo_root / relative)
        candidate = _symbol_dumps(candidate_root / relative)
        if base is None or candidate is None:
            return None
        differing = {
            key
            for key in base.keys() | candidate.keys()
            if base.get(key) != candidate.get(key)
        }
        owners = {key.partition(".")[0] for key in differing if "." in key}
        for key in differing:
            if key == _MODULE_LEVEL or ("." not in key and key in owners):
                continue
            name = key.rpartition(".")[2]
            if name:
                names.add(name)
    return sorted(names)


def reach_symbol_scores(
    repo_root: Path | str | None,
    candidate_root: Path | str | None,
    production: Sequence[str],
    reach: Sequence[str],
) -> tuple[dict[str, Fraction], str]:
    """``(score per reach-tier test file, the ordering used)``. Never raises.

    A file's score is the sum, over the changed names it holds as whole words, of
    1 / (the number of reach-tier test files holding that name). A file absent from the
    mapping scores zero. The ordering names what decided it, for the evidence.
    """
    from .accept_neighbour_tests import _read_test, _scan_workers

    try:
        if repo_root is None or candidate_root is None:
            return {}, "selection_order:no_candidate_root"
        if not reach:
            return {}, "selection_order:no_reach_tier"
        root, candidate = Path(repo_root), Path(candidate_root)
        names = changed_names(root, candidate, production)
        if names is None:
            return {}, "selection_order:unparseable_source"
        if not names:
            return {}, "selection_order:no_changed_symbol"
        with ThreadPoolExecutor(max_workers=_scan_workers(len(reach))) as pool:
            texts = list(pool.map(lambda entry: _read_test(root / entry), reach))
        patterns = {
            name: re.compile(rf"(?<![A-Za-z0-9_]){re.escape(name)}(?![A-Za-z0-9_])")
            for name in names
        }
        held = [
            frozenset(name for name, pattern in patterns.items() if pattern.search(text))
            for text in texts
        ]
        count = {name: sum(name in found for found in held) for name in names}
        scores = {
            entry: sum((Fraction(1, count[name]) for name in found), Fraction(0))
            for entry, found in zip(reach, held)
        }
        return scores, f"changed_symbols:{len(names)}"
    except Exception as exc:  # evidence only: a failure is named and the order stays
        return {}, f"selection_order:failed:{type(exc).__name__}"
