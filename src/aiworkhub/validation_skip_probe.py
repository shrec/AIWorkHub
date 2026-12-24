"""Role-bearing pytest rows whose every selected test skips on this host (NF-2026-02798).

A card's regression-role row named POSIX-only test files; on the Windows host
all 36 tests skipped (rc 0, ``passed=0``), and the behavioral gate failed the
candidate only after a full provider run.  ``--setup-plan`` runs every item's
setup phase -- where ``skip``/``skipif`` markers and ``importorskip`` are
evaluated -- but never its call phase, so a bounded subprocess answers "would
any test run here?" without executing test bodies.  (``--collect-only``
evaluates no markers and would report every skipped test as collected.)

Refusal: ``role_row_all_skipped:row=<index>,role=<role>,reason=<reason>``.

The two probe runs import every test module of the row on the host, before the
worker starts: 16-164 s per launch on this repository, with no refusal in the
first 70 launches.  So the row's files are read first, and the subprocess only
runs when no file's text already shows a test that cannot skip.

Fail open (``None``) for everything the probe cannot judge: a row without a
role (or only ``generic``), a non-pytest row, a row naming no test path, a path
that does not exist yet (the worker creates it), a path outside the repo, a
probe that times out, errors, or exits non-zero, and an unparsable summary.
The behavioral gate (``quality_evidence``) still fails closed at finalization.
"""

from __future__ import annotations

import os
import posixpath
import re
import subprocess
import sys
from pathlib import Path
from typing import Any, Mapping

from . import worker_workspace

ROLE_ROW_ALL_SKIPPED = "role_row_all_skipped"
PROBE_TIMEOUT_SECONDS = 60
_REASON_LIMIT = 200
_PYTEST_PROGRAMS = frozenset({"pytest", "py.test"})
_VERBOSITY_TOKEN = re.compile(r"^-(?:q+|v+)$")
_VERBOSITY_LONG = frozenset({"--quiet", "--verbose"})
_SKIP_LINE = re.compile(r"^SKIPPED \[\d+\] .*?:\d+: (?P<reason>.*)$")
_COLLECTED_LINE = re.compile(r"^(?:(?P<selected>\d+)/\d+|(?P<only>\d+)) tests? collected")
# Counts that do not mean "a test ran or was expected to"; any other word does.
_NEUTRAL_TALLY_WORDS = frozenset({"skipped", "warning", "deselected"})


def _program_name(token: str) -> str:
    name = posixpath.basename(token.replace("\\", "/")).lower()
    return name[:-4] if name.endswith(".exe") else name


def _pytest_arguments(tokens: list[str]) -> list[str] | None:
    """The argument tail of a pytest invocation, else ``None`` (non-pytest row)."""
    if not tokens:
        return None
    head = _program_name(tokens[0])
    if head in _PYTEST_PROGRAMS:
        return list(tokens[1:])
    if head.startswith("python") and tokens[1:3] == ["-m", "pytest"]:
        return list(tokens[3:])
    return None


def _may_all_skip(path: Path, whole_file: bool) -> bool:
    """False when the text proves some selected test runs; reads the file, runs nothing.

    ponytail: counts words, so one class-level ``skip`` over several tests, or a
    ``-k`` picking only skipped ones, reads as "runs" and fails open.
    """
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return True
    if any(mark in text for mark in ("pytestmark", "importorskip", "allow_module_level")):
        return True
    skips = text.count("skip")
    return skips >= text.count("def test_") if whole_file else skips > 0


def _probe_worthy(root: Path, cwd: Path, arguments: list[str]) -> bool:
    """True when the row names test paths, all exist in the repo and all may fully skip."""
    options_with_value = worker_workspace._VALIDATION_OPTIONS_WITH_VALUE
    skip_next = False
    named = 0
    for token in arguments:
        if skip_next:
            skip_next = False
            continue
        if token in options_with_value:
            skip_next = True
            continue
        if not token or token.startswith("-"):
            continue
        raw = token.split("::", 1)[0]
        if any(character in raw for character in "*?["):
            return False
        if not ("/" in raw or "\\" in raw or raw.endswith(".py")):
            continue
        candidate = (cwd / raw).resolve()
        if not candidate.is_relative_to(root) or not candidate.exists():
            return False
        if candidate.is_file() and not _may_all_skip(candidate, "::" not in token):
            return False
        named += 1
    return named > 0


def _probe_arguments(arguments: list[str], mode: list[str]) -> list[str]:
    kept = [
        token
        for token in arguments
        if not _VERBOSITY_TOKEN.match(token) and token not in _VERBOSITY_LONG
    ]
    return [*mode, "-q", "-p", "no:cacheprovider", *kept]


def _skip_reason(stdout: str) -> str:
    for line in stdout.splitlines():
        match = _SKIP_LINE.match(line.strip())
        if match is not None and match.group("reason").strip():
            return " ".join(match.group("reason").split())[:_REASON_LIMIT]
    return "unspecified"


def _run_pytest(cwd: Path, probe_arguments: list[str]) -> str | None:
    """Stdout of one bounded pytest run that exited 0, else ``None`` (fail open)."""
    env = dict(os.environ)
    env["PYTHONDONTWRITEBYTECODE"] = "1"  # the probe runs in the canonical repo
    try:
        done = subprocess.run(
            [sys.executable, "-m", "pytest", *probe_arguments],
            cwd=cwd,
            env=env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=PROBE_TIMEOUT_SECONDS,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return done.stdout if done.returncode == 0 else None


def _selected_count(stdout: str) -> int | None:
    count: int | None = None
    for line in stdout.splitlines():
        match = _COLLECTED_LINE.match(line.strip())
        if match is not None:
            count = int(match.group("selected") or match.group("only"))
    return count


def _all_skipped_reason(cwd: Path, arguments: list[str]) -> str | None:
    """The skip reason when the probe proves every selected test skips, else ``None``.

    ``--setup-plan`` never reports a test whose setup passes (no call phase
    runs), so "all skipped" is the setup-plan skip count equalling the
    ``--collect-only`` selected count -- two bounded runs, each failing open.
    """
    from . import quality_evidence  # lazy: keeps this module import-light

    collected = _run_pytest(cwd, _probe_arguments(arguments, ["--collect-only"]))
    selected = None if collected is None else _selected_count(collected)
    if not selected:
        return None
    planned = _run_pytest(cwd, _probe_arguments(arguments, ["--setup-plan", "-rs"]))
    if planned is None:
        return None
    tally = quality_evidence._pytest_tally({"command": "pytest", "stdout_tail": planned})
    if tally is None or tally.get("skipped", 0) != selected:
        return None
    if any(count for word, count in tally.items() if word not in _NEUTRAL_TALLY_WORDS):
        return None
    return _skip_reason(planned)


def role_row_all_skipped_refusal(repo: Path, card: Mapping[str, Any]) -> str | None:
    """``role_row_all_skipped:...`` for the first role-bearing row whose tests all skip."""
    from . import quality_evidence  # lazy: keeps this module import-light

    commands = card.get("validation")
    roles = card.get("validation_roles")
    if not isinstance(commands, (list, tuple)) or not isinstance(roles, (list, tuple)):
        return None
    if len(roles) != len(commands):
        return None
    root = Path(repo).resolve()
    for index, (command, role) in enumerate(zip(commands, roles)):
        if not isinstance(command, str) or not command.strip():
            continue
        try:
            parts = quality_evidence.validation_role_parts(role)
        except ValueError:
            continue
        if all(part == quality_evidence.VALIDATION_ROLE_GENERIC for part in parts):
            continue
        try:
            tokens, _components, _tmpdir, cd_relative = (
                worker_workspace._parse_validation_command_detailed(command)
            )
        except worker_workspace.WorkspaceError:
            continue
        arguments = _pytest_arguments(tokens)
        if arguments is None:
            continue
        cwd = (root / cd_relative).resolve() if cd_relative else root
        if not cwd.is_relative_to(root) or not cwd.is_dir():
            continue
        if not _probe_worthy(root, cwd, arguments):
            continue
        reason = _all_skipped_reason(cwd, arguments)
        if reason is not None:
            role_text = quality_evidence.VALIDATION_ROLE_SEPARATOR.join(parts)
            return f"{ROLE_ROW_ALL_SKIPPED}:row={index},role={role_text},reason={reason}"
    return None
