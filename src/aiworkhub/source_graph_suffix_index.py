"""Suffix lookups for cross-file import resolution (NF-2026-03079).

Every cross-file import match in ``source_graph`` is ``str.endswith`` on a
casefolded, extension-free path, and scanning every module per import made a
cold build quadratic (grpc: 298 M ``str.endswith`` calls in one pass).
:class:`SuffixIndex` answers "which keys end with S" by keeping the keys
reversed and sorted and bisecting for the prefix ``reversed(S)``: one
O(n log n) build per resolver pass, then O(log n + hits) per lookup.

Lookups return positions into the caller's own sequence, ascending, so a
caller keeps the order its module query returned and every "exactly one hit"
decision. Normalization stays in ``source_graph``; this module never imports it.
"""

from __future__ import annotations

from bisect import bisect_left
from collections.abc import Iterable, Sequence

__all__ = ["ImportFileIndex", "PythonModuleIndex", "SuffixIndex"]

_PACKAGE_INIT = "/__init__"


class SuffixIndex:
    """Positions whose key ends with a suffix (plain, unbounded ``str.endswith``)."""

    __slots__ = ("_positions", "_reversed")

    def __init__(self, entries: Iterable[tuple[str, int]]) -> None:
        pairs = sorted((key[::-1], position) for key, position in entries)
        self._reversed = [key for key, _ in pairs]
        self._positions = [position for _, position in pairs]

    def ending_with(self, suffix: str) -> set[int]:
        """Every position with a key ending in ``suffix``; one key per hit is visited."""

        needle = suffix[::-1]
        keys = self._reversed
        hits: set[int] = set()
        index = bisect_left(keys, needle)
        while index < len(keys) and keys[index].startswith(needle):
            hits.add(self._positions[index])
            index += 1
        return hits


class PythonModuleIndex:
    """Module files by the ``/`` path suffix a dotted Python import names.

    A module's key is ``"/" + stem`` (casefolded, ``\\`` -> ``/``, ``.py``
    removed) and, for a package ``.../__init__``, also ``"/" + package``. One
    lookup of ``"/" + suffix`` is therefore "the stem equals the suffix or ends
    with it at a ``/`` boundary, with or without a trailing ``/__init__``". A
    suffix without a ``/`` is never evidence: ``import ast`` must not match
    ``source_graph_ast.py``.
    """

    __slots__ = ("_index", "modules")

    def __init__(self, modules: Sequence[str]) -> None:
        self.modules = list(modules)
        entries: list[tuple[str, int]] = []
        for position, path in enumerate(self.modules):
            stem = path.replace("\\", "/").casefold()
            if stem.endswith(".py"):
                stem = stem[:-3]
            entries.append(("/" + stem, position))
            if stem.endswith(_PACKAGE_INIT):
                entries.append(("/" + stem[: -len(_PACKAGE_INIT)], position))
        self._index = SuffixIndex(entries)

    def files_at(self, suffix: str) -> list[str]:
        """Module paths, in input order, whose path ends at ``suffix``."""

        if not suffix or "/" not in suffix:
            return []
        hits = self._index.ending_with("/" + suffix.casefold())
        return [self.modules[position] for position in sorted(hits)]


class ImportFileIndex:
    """``source_graph._normalized_import_matches_file`` against many files at once.

    ``file_forms[i]`` is ``_normalized_candidate_file`` of candidate ``i``
    (``None`` never matches). A target form ``(bare_stem, suffixes)`` matches a
    file when the bare stem equals the file's stem or the file's extension-free
    path ends with any suffix -- NOT bounded at ``/``, exactly the pairwise rule.
    """

    __slots__ = ("_stems", "_suffixes")

    def __init__(self, file_forms: Iterable[tuple[str, str] | None]) -> None:
        self._stems: dict[str, list[int]] = {}
        entries: list[tuple[str, int]] = []
        for position, form in enumerate(file_forms):
            if form is None:
                continue
            self._stems.setdefault(form[0], []).append(position)
            entries.append((form[1], position))
        self._suffixes = SuffixIndex(entries)

    def matching(self, target_form: tuple[str, tuple[str, ...]] | None) -> list[int]:
        """Ascending candidate positions the normalized target matches."""

        if target_form is None:
            return []
        bare_stem, suffixes = target_form
        hits = set(self._stems.get(bare_stem, ())) if bare_stem else set()
        for suffix in suffixes:
            hits |= self._suffixes.ending_with(suffix)
        return sorted(hits)
