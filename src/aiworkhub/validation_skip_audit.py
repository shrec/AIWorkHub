"""Audit a green pytest validation for tests skipped for an environment reason.

NF-2026-02307: inside the AppContainer validation lane the sandbox tests are
skipped (the lane cannot nest the sandbox) yet the row exited 0 and was
reported green, so M6 cards passed validation while the code was broken.  A
declared pytest command whose tests were skipped *because of the sandbox* did
not prove anything; this module names those skips so ``run_validations`` can
refuse to count the row as passed and route it to the manager (host replay).

The audit is classification only and never executes anything.  Skip reasons
are authored by the candidate's tests, so the verdict can only ever *withhold*
a green; it names no trusted authority and cannot launch a host run.

The lane injects ``-rs`` through ``PYTEST_ADDOPTS``, but pytest's ``-r`` is a
store option, so a declared ``-r<chars>`` on the command line wins over it.
``argv_with_skip_report`` therefore adds the letter ``s`` to the last declared
``-r`` of a pytest argv, keeping the letters the card wrote.

Fail closed: ``--no-summary`` or a suppressed report can still hide the reasons.
The skipped count pytest printed in its final summary line must be fully
accounted for by parsed ``SKIPPED`` lines, otherwise the reasons are unreadable
and the row is withheld as environmental (``skip_reasons_unreadable``).
"""

from __future__ import annotations

import ast
import posixpath
import re
import tokenize
from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from pathlib import Path, PurePosixPath
from typing import Any, NamedTuple

# The one marker vocabulary (case-insensitive substrings of the skip reason).
ENVIRONMENT_SKIP_MARKERS: tuple[str, ...] = (
    "appcontainer",
    "sandbox lane",
    "nested sandbox",
    "inside the sandbox",
    "not available in the lane",
    "requires host",
)
# NF-2026-02630: the word the sandbox markers share.  Not a marker: it names an
# environment skip only in a test file the candidate changed.
SANDBOX_SKIP_HINT = "sandbox"

SKIP_REPORT_FLAG = "-rs"
# Files whose presence decides pytest's rootdir (NF-2026-02371 F1).
PYTEST_ROOTDIR_FILES = frozenset(
    {"pytest.ini", ".pytest.ini", "pyproject.toml", "tox.ini", "setup.cfg"}
)
VALIDATION_ENV_SKIPPED = "validation_env_skipped"
SKIP_REASONS_UNREADABLE = "skip_reasons_unreadable"
# NF-2026-02371: env-skip authored only by canonical-unchanged test files.
ENV_SKIP_CANONICAL = "validation_env_skip_canonical"
# NF-2026-02374: env-skip in a test file the candidate changed; routed, marked.
ENV_SKIP_CANDIDATE_CHANGED = "validation_env_skip_candidate_changed"
ENV_SKIP_CANDIDATE_AUTHORED = "env_skip_candidate_authored"
# NF-2026-02747: candidate-changed conftests on a routed skip's path (subset of the marker).
ENV_SKIP_CHANGED_CONFTESTS = "env_skip_changed_conftests"
# Row keys whose skipped-path list routes the row's command to the host stage.
ENV_SKIP_ROUTED_KEYS: tuple[str, ...] = (ENV_SKIP_CANONICAL, ENV_SKIP_CANDIDATE_CHANGED)
HOST_STAGE_COMMAND = "host_stage_command"
# NF-2026-01170: why a green env-skip row was withheld instead of routed (absent when routed).
ENV_SKIP_ROUTE_WITHHELD_REASON = "env_skip_route_withheld_reason"
MAX_REPORTED_SKIPS = 64
MAX_REASON_CHARS = 300
MAX_LINE_CHARS = 4096
# NF-2026-02933: a pre-existing marker-less sandbox-hint skip the host reproduced
# (``known_unknown`` kind) and the host row key listing those skips.
HOST_PLATFORM_SKIP = "host_platform_skip"
HOST_PLATFORM_SKIPS = "host_platform_skips"
MAX_SKIP_SOURCE_BYTES = 4_000_000

_ANSI_ESCAPE = re.compile(r"\x1b\[[0-9;]*m")
_SKIP_PREFIX = "SKIPPED ["


def argv_with_skip_report(argv: Sequence[str]) -> list[str]:
    """*argv* with the skip letter ``s`` added to its last declared pytest ``-r``.

    Unchanged when no ``-r`` is declared (``PYTEST_ADDOPTS`` ``-rs`` covers that)
    or when the letters after the last ``N`` already hold ``s``, ``a`` or ``A``.
    Both ``-rxX`` and ``-r xX`` are edited in place; tokens after ``--`` are
    never read or touched.  Pytest reads the letters in order, so ``-rN`` ->
    ``-rNs`` reports skips again.
    """
    out = list(argv)
    last: tuple[int, bool] | None = None  # (index of the letters token, separate form)
    for index, token in enumerate(out):
        if token == "--":
            break
        if token == "-r" and index + 1 < len(out) and out[index + 1] != "--":
            last = (index + 1, True)
        elif token.startswith("-r") and len(token) > 2:
            last = (index, False)
    if last is None:
        return out
    position, separate = last
    letters = out[position] if separate else out[position][2:]
    if set(letters.rpartition("N")[2]) & set("saA"):
        return out
    out[position] += SKIP_REPORT_FLAG[-1]
    return out


def is_environment_reason(reason: str) -> bool:
    lowered = reason.lower()
    return any(marker in lowered for marker in ENVIRONMENT_SKIP_MARKERS)


def has_sandbox_hint(reason: str) -> bool:
    """True when *reason* mentions the sandbox; alone this never makes an env skip."""
    return SANDBOX_SKIP_HINT in reason.lower()


def parse_skip_line(raw_line: str) -> tuple[int, str, str] | None:
    """``(count, location, reason)`` of one ``SKIPPED [n] loc: reason`` line.

    Linear-time string parsing (no backtracking regex): the count ends at the
    first ``"] "`` and the location at the first ``": "`` after it (a Windows
    drive colon is followed by a backslash, never a space).  A module-level
    skip reports no line number; a line without a reason yields ``""``.
    """
    line = _ANSI_ESCAPE.sub("", raw_line[:MAX_LINE_CHARS]).strip()
    if not line.startswith(_SKIP_PREFIX):
        return None
    count_text, separator, rest = line[len(_SKIP_PREFIX) :].partition("] ")
    if not separator or not (count_text.isascii() and count_text.isdigit()):
        return None
    location, _, reason = rest.partition(": ")
    return int(count_text), location.strip(), reason.strip()


class EnvSkipScan(NamedTuple):
    """One parse of a ``-rs`` report (NF-2026-01150).

    ``skips`` is the stored list, capped at ``MAX_REPORTED_SKIPS`` (plus the one
    ``skip_reasons_unreadable`` entry).  ``paths`` is every distinct skipping
    file of ALL parsed env-skip locations, uncapped by the stored list, or
    ``None`` when some location is unparseable.  ``truncated`` is true only when
    an env-skip entry was actually dropped: an unparseable location or fewer
    parsed skips than pytest reported.  ``hinted`` (NF-2026-02630) is every
    distinct file of the marker-less sandbox-hint skips, ``None`` standing for
    an unparseable location, whether or not they were counted as env skips.
    """

    skips: list[dict[str, Any]]
    paths: list[str] | None
    truncated: bool
    hinted: tuple[str | None, ...] = ()


def _normalized_paths(paths: Iterable[str]) -> frozenset[str]:
    """Candidate changed paths in the form :func:`skip_location_path` returns."""
    return frozenset(posixpath.normpath(str(item).replace("\\", "/")) for item in paths)


def scan_environment_skips(
    output: str,
    expected_skipped: int | None = None,
    *,
    hint_scope: Collection[str | None] | None = None,
) -> EnvSkipScan:
    """Parse *output* once: stored env-skip entries plus the full routing path set.

    NF-2026-02630: with *hint_scope* (normalized paths) a marker-less skip whose
    reason carries the sandbox hint is an env skip too when its file is in the
    scope or its location is unparseable.  Without it only markers count.
    """
    found: list[dict[str, Any]] = []
    paths: list[str] = []
    seen: set[str] = set()
    hinted: dict[str | None, None] = {}  # ordered set
    truncated = False
    parsed_total = 0
    for raw_line in str(output or "").splitlines():
        parsed = parse_skip_line(raw_line)
        if parsed is None:
            continue
        count, location, reason = parsed
        parsed_total += count
        marked = is_environment_reason(reason)
        if not marked and not has_sandbox_hint(reason):
            continue
        path = skip_location_path(location)
        if not marked:
            hinted[path] = None
            if hint_scope is None or (path is not None and path not in hint_scope):
                continue
        if path is None:
            truncated = True
        elif path not in seen:
            seen.add(path)
            paths.append(path)
        if len(found) < MAX_REPORTED_SKIPS:
            found.append(
                {"location": location, "count": count, "reason": reason[:MAX_REASON_CHARS]}
            )
    if isinstance(expected_skipped, int) and expected_skipped > parsed_total:
        truncated = True  # pytest reported skips whose reasons were never printed
        found.append(
            {
                "location": "",
                "count": expected_skipped - parsed_total,
                "reason": SKIP_REASONS_UNREADABLE,
            }
        )
    routable = None if truncated or not paths else paths
    return EnvSkipScan(found, routable, truncated, tuple(hinted))


def environment_skips(output: str, expected_skipped: int | None = None) -> list[dict[str, Any]]:
    """Skipped tests of a pytest run whose skip reason names the environment.

    *output* is the captured ``-rs`` style stdout.  Each entry carries the
    ``location`` (``path:line``; pytest's ``-rs`` reports the skip location,
    not a node id), the grouped ``count`` and the ``reason``.  Skips with any
    other reason (``skipif(os.name ...)``) are not reported.  When
    *expected_skipped* (pytest's own final-summary count) exceeds the sum of
    ALL parsed ``SKIPPED`` counts, whatever their reason, the reasons were not
    printed and one ``skip_reasons_unreadable`` entry is returned.  The list is
    capped at ``MAX_REPORTED_SKIPS``.  Bounded and deterministic.
    """
    return scan_environment_skips(output, expected_skipped).skips


def env_skip_row_fields(skips: list[dict[str, Any]]) -> dict[str, Any]:
    """Row fields that turn a green pytest row into an environmental non-pass.

    Reuses the lane vocabulary ``validation_environment`` (``failure_class``)
    that ``validation_runner.match_validation_environment_signature`` already
    maps to the typed ``validation_environment`` disposition, so the card goes
    to the manager instead of automatic rework.  ``returncode`` becomes
    ``None`` (as for a lane infrastructure row) so every existing failing-row
    predicate treats the row as not passed; the real exit status is kept as
    ``pytest_returncode``.
    """
    from .build_lane import VALIDATION_ENVIRONMENT_CLASS

    listed = ", ".join(f"{item['location']} ({item['reason']})" for item in skips)
    return {
        "returncode": None,
        "pytest_returncode": 0,
        "failure_class": VALIDATION_ENVIRONMENT_CLASS,
        VALIDATION_ENV_SKIPPED: True,
        "infrastructure": f"{VALIDATION_ENV_SKIPPED}:{listed}"[:1_000],
        "env_skipped_tests": [dict(item) for item in skips],
    }


def _split_skip_location(location: str) -> tuple[str, int | None]:
    """``(path text, line)`` of one ``-rs`` skip location; ``line`` is ``None`` when absent."""
    text = str(location or "").strip().replace("\\", "/")
    head, separator, tail = text.rpartition(":")
    if separator and tail.isascii() and tail.isdigit():
        return head, int(tail)
    return text, None


def skip_location_path(location: str) -> str | None:
    """Repo-relative POSIX path of one ``-rs`` skip location; ``None`` if unparseable.

    ``path:line`` and module-level ``path`` both read as ``path``.  An absolute,
    drive-qualified or ``..`` location, or a non-``.py`` file, cannot be compared
    to the candidate's repo-relative changed paths, so it is refused.
    """
    text, _line = _split_skip_location(location)
    pure = PurePosixPath(text)
    if (
        not text
        or not text.endswith(".py")
        or ":" in text
        or text.startswith(("-", "@"))
        or pure.is_absolute()
        or ".." in pure.parts
    ):
        return None
    return posixpath.normpath(text)


def _skip_line_number(location: str) -> int | None:
    """The 1-based line of a ``path:line`` skip location; ``None`` for a module-level one."""
    _text, number = _split_skip_location(location)
    return number if number is not None and number >= 1 else None


def _source_lines(root: Path, path: str) -> list[bytes] | None:
    """The byte lines of ``root/path``; ``None`` when absent, not a file, unreadable or too large."""
    file = Path(root) / path
    try:
        if not file.is_file():
            return None
        with file.open("rb") as handle:
            data = handle.read(MAX_SKIP_SOURCE_BYTES + 1)
    except OSError:
        return None
    if len(data) > MAX_SKIP_SOURCE_BYTES:
        return None
    return data.splitlines()


# NF-2026-02989: ``pytest -rs`` reports a ``skipif`` mark at its FIRST decorator
# line, but a multi-line ``@pytest.mark.skipif(`` keeps its reason on a later
# line.  Such a skip is judged on its whole bracketed statement, bounded here.
MAX_SKIP_STATEMENT_LINES = 30
# A line that starts a skip / skipif decorator or call statement.
_SKIP_STATEMENT_START = re.compile(
    rb"^[ \t]*(?:@[ \t]*)?(?:[A-Za-z_]\w*[ \t]*\.[ \t]*)*(?:skip|skipif|skipIf|skipUnless)[ \t]*\("
)
_OPEN_BRACKETS = frozenset({"(", "[", "{"})
_CLOSE_BRACKETS = frozenset({")", "]", "}"})


def skip_statement_span(lines: list[bytes], number: int) -> int | None:
    """Line count of the skip statement that starts at 1-based line *number*; ``None`` if none.

    The line must start a skip/skipif decorator or call statement and its
    brackets must close within :data:`MAX_SKIP_STATEMENT_LINES` lines (Python's
    own tokenizer, so a bracket inside a string literal is never counted).  An
    out-of-range line, undecodable bytes, a tokenizer error or a statement left
    open past the bound yields ``None`` (fail closed: no statement, no exemption).
    """
    if number < 1 or number > len(lines) or _SKIP_STATEMENT_START.match(lines[number - 1]) is None:
        return None
    window = lines[number - 1 : number - 1 + MAX_SKIP_STATEMENT_LINES]
    try:
        texts = [line.decode("utf-8") + "\n" for line in window]
    except UnicodeDecodeError:
        return None
    feed = iter(texts)
    depth = 0
    try:
        for token in tokenize.generate_tokens(lambda: next(feed, "")):
            if token.type != tokenize.OP:
                continue
            if token.string in _OPEN_BRACKETS:
                depth += 1
            elif token.string in _CLOSE_BRACKETS:
                depth -= 1
                if depth <= 0:
                    return token.end[0] if depth == 0 else None
    except (tokenize.TokenError, SyntaxError):
        return None
    return None


def _block_count(lines: list[bytes], block: list[bytes]) -> int:
    """How often *block* occurs as a contiguous run of *lines* (bounded: files are size-capped)."""
    size = len(block)
    if not size:
        return 0
    head = block[0]
    return sum(
        1
        for index, line in enumerate(lines)
        if line == head and lines[index : index + size] == block
    )


def _literal_runs(block: list[bytes]) -> list[str]:
    """The values of each run of adjacent string literals in *block* (implicit concatenation).

    NF-2026-03030: ``reason="a " "b"`` is one value ``a b`` at runtime but never
    a raw substring of its source. Runs are separated by any other token, so a
    reason never matches across two different arguments. An undecodable block,
    a tokenizer error or a literal Python cannot evaluate yields what was read
    so far (fail closed: a shorter list can only exempt less).
    """
    try:
        texts = [line.decode("utf-8") + "\n" for line in block]
    except UnicodeDecodeError:
        return []
    feed = iter(texts)
    runs: list[str] = []
    current: list[str] | None = None
    layout = (tokenize.NL, tokenize.COMMENT, tokenize.NEWLINE, tokenize.INDENT, tokenize.DEDENT)
    try:
        for token in tokenize.generate_tokens(lambda: next(feed, "")):
            if token.type == tokenize.STRING:
                try:
                    value = ast.literal_eval(token.string)
                except (ValueError, SyntaxError):
                    value = None
                if isinstance(value, str):
                    current = [*(current or []), value]
                    continue
            elif token.type in layout:
                continue
            if current is not None:
                runs.append("".join(current))
            current = None
    except (tokenize.TokenError, SyntaxError):
        pass
    if current is not None:
        runs.append("".join(current))
    return runs


def _reason_in_statement(reason: str, block: list[bytes], *, literals: bool = True) -> bool:
    """True when *reason* is literally in *block*'s bytes or in one joined literal run of it."""
    if reason.encode("utf-8") in b"\n".join(block):
        return True
    return literals and any(reason in run for run in _literal_runs(block))


_DEF_TEST_LINE = re.compile(rb"^[ \t]*(?:async[ \t]+)?def[ \t]+test")


def _fixture_skip_is_preexisting(
    reason: str, number: int, candidate: list[bytes], base: list[bytes]
) -> bool:
    """NF-2026-03337: a skip a fixture raised, reported at the test's own ``def`` line.

    Fail closed: every unknown (syntax error, undecodable file, no or several
    skip statements, a module-level statement) answers ``False``.
    """
    line = candidate[number - 1]
    if _DEF_TEST_LINE.match(line) is None:
        return False
    copies = base.count(line)
    if copies < 1 or candidate.count(line) > copies:
        return False
    hits: list[int] = []
    for index in range(len(candidate)):
        span = skip_statement_span(candidate, index + 1)
        if span is not None and _reason_in_statement(reason, candidate[index : index + span]):
            hits.append(index + 1)
    if len(hits) != 1:
        return False
    try:
        tree = ast.parse(b"\n".join(candidate))
    except (SyntaxError, ValueError, RecursionError, MemoryError):
        return False
    for node in tree.body:
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            continue
        start = min([node.lineno, *(d.lineno for d in node.decorator_list)])
        end = node.end_lineno
        if end is None or not start <= hits[0] <= end:
            continue
        block = candidate[start - 1 : end]
        return _block_count(base, block) == 1 and _block_count(candidate, block) == 1
    return False


def is_preexisting_platform_skip(
    location: str,
    reason: str,
    scope: Collection[str],
    candidate_root: Path | None,
    base_root: Path | None,
) -> bool:
    """True when a host-reported skip is a PRE-EXISTING host-platform skip (NF-2026-02933).

    The one narrow, deterministic rule: the skip is a marker-less sandbox-hint
    skip (a marker reason is a real environment skip and keeps failing, as
    NF-2026-02371/02374 require); its location is ``path:line`` with ``path``
    in *scope* (the files the command was routed for); and the byte line
    ``line`` of ``candidate_root/path`` (the sealed candidate, not the host
    tree its tests may rewrite) both contains the reason text literally and is
    byte-identical to some line of ``base_root/path`` (the canonical base),
    and the candidate file holds no more copies of that line than the base, so
    a skip decorator the candidate copied onto a new test is never exempt.
    ``pytest -rs`` reports a ``pytest.skip(...)`` call at its own line and a
    ``skipif`` mark at the first decorator line, so that line names the reason.
    NF-2026-02989: when that line starts a skip/skipif statement spanning more
    lines (:func:`skip_statement_span`), the same rule applies to the WHOLE
    bounded statement instead: the reason appears anywhere inside it, the
    statement occurs byte-identically (as a contiguous run) in the base, and the
    candidate holds no more copies of it than the base.
    NF-2026-03337: newer pytest reports a skip a fixture raised at the test's own
    ``def test`` line; such a line (present in the base, no more copies in the
    candidate) is pre-existing when exactly one skip statement of the candidate
    holds the reason and the whole top-level function or class containing it,
    decorators included, is byte-identical (one copy) in the base and candidate.
    An unknown base or candidate, an absent, unreadable or oversized file, a
    module-level location, a line out of range or a line the candidate added,
    copied or changed is never pre-existing (fail closed: the host stage fails it).
    """
    if candidate_root is None or base_root is None:
        return False
    if (
        not reason
        or reason == SKIP_REASONS_UNREADABLE
        or is_environment_reason(reason)
        or not has_sandbox_hint(reason)
    ):
        return False
    path = skip_location_path(location)
    number = _skip_line_number(location)
    if path is None or number is None or path not in scope:
        return False
    candidate = _source_lines(candidate_root, path)
    base = _source_lines(base_root, path)
    if candidate is None or base is None or number > len(candidate):
        return False
    span = skip_statement_span(candidate, number)
    if span is not None and span > 1:
        block = candidate[number - 1 : number - 1 + span]
        if not _reason_in_statement(reason, block):
            return False
        block_copies = _block_count(base, block)
        return block_copies >= 1 and _block_count(candidate, block) <= block_copies
    line = candidate[number - 1]
    if not _reason_in_statement(reason, [line], literals=span is not None):
        return _fixture_skip_is_preexisting(reason, number, candidate, base)
    copies = base.count(line)
    return copies >= 1 and candidate.count(line) <= copies


def environment_skip_paths(skips: list[dict[str, Any]]) -> list[str] | None:
    """Distinct files named by env-skip entries, in order; ``None`` if any is unparseable."""
    paths: list[str] = []
    for item in skips:
        path = skip_location_path(str(item.get("location") or ""))
        if path is None:
            return None
        if path not in paths:
            paths.append(path)
    return paths or None


def conftest_chain(path: str) -> list[str]:
    """Every ``conftest.py`` pytest may load for *path*, root first."""
    parents = PurePosixPath(path).parts[:-1]
    return ["/".join((*parents[:depth], "conftest.py")) for depth in range(len(parents) + 1)]


def env_skip_split_or_reason(
    skips: list[dict[str, Any]],
    changed_paths: Collection[str],
    *,
    scan: EnvSkipScan | None = None,
) -> tuple[tuple[list[str], list[str]] | None, str]:
    """``(split, "")`` when routable, else ``(None, reason)`` naming the withhold branch.

    The one definition of the routing decision (NF-2026-01170); the reason is one
    of ``no_env_skips``, ``report_truncated``, ``unparseable_location`` or
    ``rootdir_file_changed:<path>``.

    NF-2026-02747: a candidate-changed ``conftest.py`` on a skipping file's
    conftest chain no longer withholds (that made every conftest-editing card
    unwinnable in the lane); it is appended to the candidate-authored list so
    the row routes like a candidate-changed skipping file and the host decides.

    NF-2026-01150: with *scan* (from :func:`scan_environment_skips`) the path set
    comes from ALL parsed env-skip locations and the report is truncated only
    when an entry was actually dropped, so a complete parse of >= 64 locations
    routes like a short one.  Without *scan* the stored list is all that is
    known, so a list at the cap stays withheld (fail closed).
    """
    if scan is None:
        truncated = len(skips) >= MAX_REPORTED_SKIPS
        paths = environment_skip_paths(skips)
    else:
        truncated = scan.truncated
        paths = list(scan.paths) if scan.paths else None
    if not skips:
        return None, "no_env_skips"
    if truncated:
        return None, "report_truncated"  # an unlisted skip could be candidate-authored
    if paths is None:
        return None, "unparseable_location"
    changed = _normalized_paths(changed_paths)
    # A changed ini file can move pytest's rootdir, so skip locations stop being repo-relative.
    for path in sorted(changed):
        if PurePosixPath(path).name in PYTEST_ROOTDIR_FILES:
            return None, f"rootdir_file_changed:{path}"
    authored = [path for path in paths if path in changed]
    conftests = sorted(
        {conftest for path in paths for conftest in conftest_chain(path) if conftest in changed}
    )
    authored.extend(conftest for conftest in conftests if conftest not in authored)
    return (paths, authored), ""


def env_skip_path_split(
    skips: list[dict[str, Any]],
    changed_paths: Collection[str],
    *,
    scan: EnvSkipScan | None = None,
) -> tuple[list[str], list[str]] | None:
    """``(skipping files, candidate-authored ones)``; ``None`` when the row must be withheld.

    Withheld (``None``): no skips, a truncated report, an unparseable location
    or a changed pytest rootdir file.  Otherwise the second list names the
    skipping files the candidate itself changed (NF-2026-02374), followed by
    every changed ``conftest.py`` on a skipping file's path (NF-2026-02747);
    it is empty for a canonical skip.
    The withhold reason is :func:`env_skip_split_or_reason`'s second element.
    """
    return env_skip_split_or_reason(skips, changed_paths, scan=scan)[0]


def canonical_env_skip_paths(
    skips: list[dict[str, Any]], changed_paths: Collection[str]
) -> list[str] | None:
    """The skipping files when none of them nor their conftests was changed, else ``None``."""
    split = env_skip_path_split(skips, changed_paths)
    if split is None or split[1]:
        return None
    return split[0]


def env_skip_canonical_fields(
    row: Mapping[str, Any], skips: list[dict[str, Any]], paths: list[str]
) -> dict[str, Any] | None:
    """Green-row evidence for a canonical-authored env-skip; ``None`` without a command."""
    command = row.get("declared_command") or row.get("command")
    if not isinstance(command, str) or not command.strip():
        return None
    prior = row.get("known_unknown")
    known = [dict(item) for item in prior if isinstance(item, Mapping)] if isinstance(prior, list) else []
    known.append(
        {
            "kind": ENV_SKIP_CANONICAL,
            "paths": list(paths),
            "reason": "environment skip in canonical-unchanged test file; host stage decides",
        }
    )
    return {
        ENV_SKIP_CANONICAL: list(paths),
        "known_unknown": known,
        "env_skipped_tests": [dict(item) for item in skips],
        HOST_STAGE_COMMAND: command,
    }


def env_skip_candidate_fields(
    row: Mapping[str, Any], skips: list[dict[str, Any]], paths: list[str], authored: list[str]
) -> dict[str, Any] | None:
    """Green-row evidence for an env-skip in a candidate-changed test file (NF-2026-02374).

    Same routing evidence as :func:`env_skip_canonical_fields`, under the
    ``validation_env_skip_candidate_changed`` kind, plus the explicit
    ``env_skip_candidate_authored`` marker listing the changed skipping files.
    NF-2026-02747: a changed ``conftest.py`` in *authored* is also listed under
    ``env_skip_changed_conftests`` so the review packet shows why it routed.
    The accept-time host stage decides; nothing runs here.
    """
    command = row.get("declared_command") or row.get("command")
    if not isinstance(command, str) or not command.strip():
        return None
    conftests = [path for path in authored if PurePosixPath(path).name == "conftest.py"]
    prior = row.get("known_unknown")
    known = [dict(item) for item in prior if isinstance(item, Mapping)] if isinstance(prior, list) else []
    entry: dict[str, Any] = {
        "kind": ENV_SKIP_CANDIDATE_CHANGED,
        "paths": list(paths),
        ENV_SKIP_CANDIDATE_AUTHORED: list(authored),
        "reason": "environment skip in candidate-changed test file; host stage decides",
    }
    fields: dict[str, Any] = {
        ENV_SKIP_CANDIDATE_CHANGED: list(paths),
        ENV_SKIP_CANDIDATE_AUTHORED: list(authored),
        "known_unknown": known,
        "env_skipped_tests": [dict(item) for item in skips],
        HOST_STAGE_COMMAND: command,
    }
    if conftests:
        entry[ENV_SKIP_CHANGED_CONFTESTS] = list(conftests)
        entry["reason"] = "environment skip under a candidate-changed conftest; host stage decides"
        fields[ENV_SKIP_CHANGED_CONFTESTS] = list(conftests)
    known.append(entry)
    return fields


def apply_env_skip_audit(
    row: Mapping[str, Any],
    output: str,
    *,
    changed_paths: Callable[[], Iterable[str]] | None = None,
) -> dict[str, Any]:
    """The single lane entry point: audit one pytest row, return it (rewritten).

    Only an exit-0 row can be rewritten; any other row is returned unchanged.
    The caller gates on its pytest-command predicate, so non-pytest rows never
    reach this function.  ``row["pytest_outcomes"]`` (the lane's own parse of
    the final summary line) supplies the skipped count for the fail-closed
    check.

    NF-2026-02371: *changed_paths* is a zero-arg callable returning the
    candidate's changed paths; it is called lazily, only for a non-timed-out
    row with env skips.  An env-skip whose every skipping file and conftest on
    its path is unchanged stays green with ``known_unknown`` evidence and a
    ``host_stage_command``.  Without the callable (default), when it raises, a
    timed-out row, or an unparseable location, the row is withheld.

    NF-2026-02374: an env-skip whose skipping file the candidate changed (no
    changed rootdir file) is routed to the accept-time host stage the same
    way, marked candidate-authored, instead of a withhold whose lane replay
    would repeat the same skip forever.  NF-2026-02747: so is one whose
    conftest chain holds a candidate-changed ``conftest.py``; the row also
    lists those conftests under ``env_skip_changed_conftests``, and the host
    stage fails closed when a routed file still env-skips there.

    NF-2026-02630: a marker-less skip whose reason carries the sandbox hint
    joins the env skips when the candidate changed its file, and is an ordinary
    skip otherwise.  When the changed paths are unknown, or its location cannot
    be compared to them, it counts as candidate-authored (fail closed).
    """
    updated = dict(row)
    if updated.get("returncode") != 0:
        return updated
    outcomes = updated.get("pytest_outcomes")
    skipped = outcomes.get("skipped") if isinstance(outcomes, Mapping) else None
    expected = skipped if isinstance(skipped, int) else None
    scan = scan_environment_skips(output, expected)
    if scan.skips or scan.hinted:
        delta: frozenset[str] | None = None
        reason = ""
        if changed_paths is None:
            reason = "no_changed_paths_callable"
        elif updated.get("timed_out"):
            reason = "timed_out"
        else:
            try:
                delta = frozenset(changed_paths())
            # Broad on purpose: WorkspaceError cannot be imported (circular) and any failure must withhold.
            except Exception as exc:
                reason = f"changed_paths_error:{type(exc).__name__}:{' '.join(str(exc).split())[:200]}"
        if scan.hinted:
            hint_scope = scan.hinted if delta is None else _normalized_paths(delta)
            scan = scan_environment_skips(output, expected, hint_scope=hint_scope)
        skips = scan.skips
        if not skips:
            return updated  # only hint skips in files the candidate did not change
        updated.pop(ENV_SKIP_ROUTE_WITHHELD_REASON, None)  # a routed row carries no reason
        fields: dict[str, Any] | None = None
        if delta is not None:
            split, reason = env_skip_split_or_reason(skips, delta, scan=scan)
            if split is not None and not split[1]:
                fields = env_skip_canonical_fields(updated, skips, split[0])
            elif split is not None:
                fields = env_skip_candidate_fields(updated, skips, split[0], split[1])
            if split is not None and fields is None:
                reason = "no_declared_command"
        if fields is None:
            fields = {**env_skip_row_fields(skips), ENV_SKIP_ROUTE_WITHHELD_REASON: reason}
        updated.update(fields)
    return updated


# NF-2026-02620: tally outcomes a routed env-skip can never explain.
_UNEXPLAINED_OUTCOMES: tuple[str, ...] = ("failed", "error", "xfailed")


def routed_env_skip_explains(row: Mapping[str, Any], tally: Mapping[str, int]) -> bool:
    """True when a green row's 0-passed *tally* is explained by its routed env-skips.

    NF-2026-02620: the one predicate deciding whether a behavioural role row
    that passed no test waits for the host stage instead of failing as
    unmeasured.  It holds only when the row was routed (a non-empty
    :data:`ENV_SKIP_ROUTED_KEYS` path list and a ``host_stage_command`` equal
    to its declared command), every ``env_skipped_tests`` entry names a
    readable environment reason, a parseable location inside the routed paths
    and a positive count, and the tally holds no failed/error/xfailed outcome
    and no passed test.  NF-2026-03056: those counts need only be at most the
    tally's ``skipped``; the remainder is non-environment skips (a platform
    ``skipif`` beside the env-skips), which the host stage still measures: it
    fails closed unless the routed command passes at least one test there.
    Anything else -- an unreadable reason, an unroutable location, a capped
    entry list (:data:`MAX_REPORTED_SKIPS` or more entries) -- is False, so the
    row stays unmeasured (fail closed).  *tally* is the runner-neutral outcome
    count map the caller parsed.
    """
    command = row.get("declared_command") or row.get("command")
    host_command = row.get(HOST_STAGE_COMMAND)
    if not isinstance(host_command, str) or not host_command.strip() or host_command != command:
        return False
    routed = next((row.get(key) for key in ENV_SKIP_ROUTED_KEYS if row.get(key)), None)
    if not isinstance(routed, list) or not all(isinstance(path, str) and path for path in routed):
        return False
    entries = row.get("env_skipped_tests")
    # A list at the stored cap may have dropped entries: never trust it to explain the skips.
    if not isinstance(entries, list) or not entries or len(entries) >= MAX_REPORTED_SKIPS:
        return False
    authored = row.get(ENV_SKIP_CANDIDATE_AUTHORED)
    hint_scope = authored if isinstance(authored, list) else []
    total = 0
    for item in entries:
        if not isinstance(item, Mapping):
            return False
        reason, count = item.get("reason"), item.get("count")
        path = skip_location_path(str(item.get("location") or ""))
        if (
            not isinstance(reason, str)
            or reason == SKIP_REASONS_UNREADABLE
            # NF-2026-02630: a sandbox hint explains a skip only in a candidate-changed file.
            or not (is_environment_reason(reason) or (has_sandbox_hint(reason) and path in hint_scope))
            or path not in routed
            or isinstance(count, bool)
            or not isinstance(count, int)
            or count < 1
        ):
            return False
        total += count
    if any(tally.get(outcome) for outcome in _UNEXPLAINED_OUTCOMES):
        return False
    skipped = tally.get("skipped")
    # NF-2026-03056: non-environment skips (a platform skipif) may sit beside the routed ones.
    return (
        tally.get("passed") == 0
        and isinstance(skipped, int)
        and not isinstance(skipped, bool)
        and total <= skipped
    )
