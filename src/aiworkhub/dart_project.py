"""Dart/Flutter project facts: the one owner (NF-2026-02251, NF-2026-02258).

``task_templates`` reads these facts and must never restate them: the
``dart_flutter_with_tests`` template accepts only ``lib/**.dart`` production
and ``test/**.dart`` test paths and validates with exactly
:data:`FLUTTER_VALIDATION`.

Pure and dependency-free: no store, lifecycle or subprocess import.
"""

from __future__ import annotations

from collections.abc import Sequence

DART_SUFFIX = ".dart"
DART_PRODUCTION_ROOT = "lib"
DART_TEST_ROOT = "test"
FLUTTER_VALIDATION: tuple[str, ...] = ("flutter analyze", "flutter test")
# Canonical work kinds the template carries; their role gates are
# ``bugfix`` -> (reproduction, regression) and ``generic`` -> (generic, generic).
DART_TEMPLATE_WORK_KINDS: frozenset[str] = frozenset({"generic", "bugfix"})


def _under(path: str, root: str) -> bool:
    return path.startswith(f"{root}/") and path.endswith(DART_SUFFIX)


def is_dart_path(path: str) -> bool:
    return path.endswith(DART_SUFFIX)


def partition_dart_paths(paths: Sequence[str]) -> tuple[list[str], list[str], list[str]]:
    """Split paths into (``lib/**.dart``, ``test/**.dart``, everything else)."""
    production: list[str] = []
    tests: list[str] = []
    other: list[str] = []
    for path in paths:
        if _under(path, DART_PRODUCTION_ROOT):
            production.append(path)
        elif _under(path, DART_TEST_ROOT):
            tests.append(path)
        else:
            other.append(path)
    return production, tests, other
