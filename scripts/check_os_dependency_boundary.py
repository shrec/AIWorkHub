#!/usr/bin/env python3
"""Fail-closed OS dependency boundary ratchet."""
from __future__ import annotations

import argparse
import json
import sys
from collections import Counter
from pathlib import Path

# Run directly -- `python3 scripts/check_os_dependency_boundary.py` -- this file's
# own package is not importable unless the caller happens to have exported
# PYTHONPATH. That made the CLI unusable standalone and left two of this script's
# own tests failing on a ModuleNotFoundError rather than on the exit codes they
# assert. The repository root is two levels up from here, so derive `src` from
# __file__ rather than depending on the environment.
_SRC = Path(__file__).resolve().parents[1] / "src"
if _SRC.is_dir() and str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from aiworkhub.development_rules import DevelopmentRulesManifest, parse_manifest_bytes  # noqa: E402

# The per-file counting moved to aiworkhub.os_dependency_scan so exit_preflight
# counts a file exactly as this ratchet does (NF-2026-02689). The names stay
# importable from here: the tests and the baseline generator read them as
# attributes of this module.
from aiworkhub.os_dependency_scan import (  # noqa: E402,F401
    AST_IMPORT_IDENTITIES,
    AST_IMPORT_MODULES,
    PATTERNS,
    _ast_import_counts,
    _code_only,
    file_counts,
)


def _python_files_without_symlinks(scan_root: Path) -> list[Path]:
    """Enumerate Python files while rejecting every symlink entry fail-closed."""
    python_files: list[Path] = []
    pending = [scan_root]
    while pending:
        directory = pending.pop()
        for entry in sorted(directory.iterdir()):
            if entry.is_symlink():
                raise ValueError(f"symlink in scan input: {entry}")
            if entry.is_dir():
                pending.append(entry)
            elif entry.is_file() and entry.suffix == ".py":
                python_files.append(entry)
    return sorted(python_files)


def load_manifest(path: Path) -> DevelopmentRulesManifest:
    if path.is_symlink() or not path.is_file():
        raise ValueError(f"manifest is missing or not a regular file: {path}")
    return parse_manifest_bytes(path.read_bytes())


def scan_repository(root: Path, manifest: DevelopmentRulesManifest) -> dict[tuple[str, str], int]:
    boundary = manifest.os_dependency_boundary
    if boundary is None:
        raise ValueError("canonical manifest has no os_dependency_boundary")
    resolved_root = root.resolve(strict=True)
    declared_scan_root = resolved_root / boundary.scan_root
    if declared_scan_root.is_symlink():
        raise ValueError("declared scan root must not be a symlink")
    scan_root = declared_scan_root.resolve(strict=True)
    if resolved_root not in scan_root.parents or not scan_root.is_dir():
        raise ValueError("scan root escapes repository or is not a directory")
    scanner_identities = tuple(sorted((*PATTERNS, *AST_IMPORT_IDENTITIES)))
    if scanner_identities != boundary.patterns:
        raise ValueError("manifest pattern identities do not match authoritative scanner")
    excluded = set(boundary.sanctioned_modules)
    counts: Counter[tuple[str, str]] = Counter()
    for path in _python_files_without_symlinks(scan_root):
        resolved = path.resolve(strict=True)
        if scan_root not in resolved.parents:
            raise ValueError(f"scan path escapes root: {path}")
        relative = resolved.relative_to(resolved_root).as_posix()
        if relative in excluded:
            continue
        source = path.read_text(encoding="utf-8")
        for identity, count in file_counts(source, relative).items():
            counts[(relative, identity)] = count
    return dict(sorted(counts.items()))


def check(root: Path, config: Path) -> list[str]:
    manifest = load_manifest(config)
    boundary = manifest.os_dependency_boundary
    if boundary is None:
        return ["missing os_dependency_boundary"]
    baseline = {(entry.path, entry.pattern): entry.count for entry in boundary.baseline}
    current = scan_repository(root, manifest)
    failures = []
    for identity, count in current.items():
        allowed = baseline.get(identity)
        if allowed is None:
            failures.append(f"new violation identity {identity[0]}:{identity[1]}={count}")
        elif count > allowed:
            failures.append(f"violation growth {identity[0]}:{identity[1]} {allowed}->{count}")
    return failures


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--root", type=Path, default=Path(__file__).resolve().parents[1])
    parser.add_argument("--config", type=Path)
    args = parser.parse_args()
    try:
        root = args.root.resolve(strict=True)
        config = args.config or root / ".aiworkhub/config/development_rules.json"
        failures = check(root, config)
    except (OSError, ValueError, UnicodeError, json.JSONDecodeError) as exc:
        if isinstance(exc, OSError) and exc.filename is not None:
            # OSError.__str__ embeds repr(filename), which doubles every
            # backslash on Windows -- fine for a Python traceback, useless
            # for a human reading this CLI's own diagnostic. Print the raw
            # path instead.
            detail = f"{exc.strerror or exc}: {exc.filename}"
        else:
            detail = str(exc)
        print(f"os-dependency boundary check failed closed: {detail}")
        return 2
    for failure in failures:
        print(failure)
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
