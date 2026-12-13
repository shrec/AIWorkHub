"""Bodygrep regex mode (NF-2026-02508): validation, ReDoS guard, killable matching.

A bodygrep query starting with ``re:`` (not quote-wrapped; the prefix rule is
``source_graph.bodygrep_regex_pattern``) is a per-line regular expression.
Python's ``re`` backtracks and cannot be interrupted in-thread, so a pattern is
bounded three ways: its size, a static guard refusing nested unbounded
quantifiers, and a per-file wall-clock deadline enforced by matching in
killable spawn processes.

``source_graph`` imports this module lazily, only for a ``re:`` page, so it
never loads on MCP initialize or the first tools/list.
"""

from __future__ import annotations

import multiprocessing
import re
import time
from collections.abc import Iterator
from dataclasses import dataclass
from queue import Empty as _QueueEmpty
from typing import Any

from . import source_graph_literal_index as sgliteral
from .source_graph import _BODYGREP_SKIP_ALL_LINES, SourceGraphError
from .source_graph_bodygrep_text import _bodygrep_match_row

BODYGREP_REGEX_MAX_PATTERN_BYTES = 512
# Per-file matcher deadline: a file still matching after this is killed with its
# process, named in ``regex_files_skipped`` and forces ``result_state`` incomplete.
BODYGREP_REGEX_FILE_DEADLINE_SECONDS = 5.0
# Bound on starting the matcher processes (spawn + import + compile).
BODYGREP_REGEX_POOL_START_SECONDS = 60.0
# A page stops (with a cursor past the last killed file) after this many kills.
BODYGREP_REGEX_MAX_SKIPPED_FILES = 8
# Files dispatched to the matcher processes per round trip.
BODYGREP_REGEX_BATCH_FILES = 256
_BODYGREP_SIGNATURE_CHARS = 320


@dataclass(frozen=True, slots=True)
class _BodygrepRegex:
    """A validated bodygrep pattern and the literal every match provably holds."""

    pattern: str
    # Case-sensitive ASCII run every matching line contains, or "" when none is
    # provably required (then no file is ever dropped on a guess).
    required: str


def _bodygrep_regex_nested_unbounded(node: Any, under_unbounded: bool = False) -> bool:
    """True when an unbounded repeat sits inside another unbounded repeat.

    Walks the parsed pattern generically: every SubPattern, list and tuple is
    descended, so groups, branches, lookarounds and conditionals are covered
    without modelling each opcode's argument layout.
    """

    from re import _constants as re_constants

    data = getattr(node, "data", None)
    if isinstance(data, list):
        repeat_ops = {
            re_constants.MAX_REPEAT, re_constants.MIN_REPEAT,
            getattr(re_constants, "POSSESSIVE_REPEAT", re_constants.MAX_REPEAT),
        }
        for op, av in data:
            if op in repeat_ops:
                _, high, sub = av
                unbounded = high == re_constants.MAXREPEAT
                if unbounded and under_unbounded:
                    return True
                if _bodygrep_regex_nested_unbounded(sub, under_unbounded or unbounded):
                    return True
            elif _bodygrep_regex_nested_unbounded(av, under_unbounded):
                return True
        return False
    if isinstance(node, (list, tuple)):
        return any(_bodygrep_regex_nested_unbounded(item, under_unbounded) for item in node)
    return False


def _bodygrep_regex_required_literal(parsed: Any) -> str:
    """Longest ASCII run of top-level literals: every match holds it verbatim.

    Each top-level item of the sequence must match, so a run of consecutive
    top-level LITERAL items is a required substring. A case-insensitive
    pattern proves nothing (``re`` folds differently from ``str.casefold``).
    """

    from re import _constants as re_constants

    if parsed.state.flags & re.IGNORECASE:
        return ""
    best = ""
    run: list[str] = []
    for op, av in [*parsed.data, (None, None)]:
        if op == re_constants.LITERAL:
            run.append(chr(av))
            continue
        text = "".join(run)
        run = []
        if text.isascii() and len(text) > len(best):
            best = text
    return best


def _bodygrep_regex_compile(pattern: str) -> _BodygrepRegex:
    """Validate a pattern or refuse it by name; never fall back to a literal."""

    from re import _parser as re_parser

    if not pattern:
        raise SourceGraphError("bodygrep_regex_invalid:empty_pattern")
    size = len(pattern.encode("utf-8", "surrogatepass"))
    if size > BODYGREP_REGEX_MAX_PATTERN_BYTES:
        raise SourceGraphError(
            f"bodygrep_regex_too_long:{size}>{BODYGREP_REGEX_MAX_PATTERN_BYTES}_bytes"
        )
    try:
        re.compile(pattern)
        parsed = re_parser.parse(pattern)
        nested = _bodygrep_regex_nested_unbounded(parsed)
    except re.error as exc:
        raise SourceGraphError(f"bodygrep_regex_invalid:{exc}") from exc
    except (RecursionError, OverflowError, ValueError) as exc:
        raise SourceGraphError(f"bodygrep_regex_invalid:{type(exc).__name__}") from exc
    if nested:
        raise SourceGraphError(
            "bodygrep_regex_nested_quantifier:an unbounded quantifier inside another "
            "unbounded quantifier can backtrack catastrophically; bound or flatten it"
        )
    return _BodygrepRegex(pattern, _bodygrep_regex_required_literal(parsed))


class _BodygrepRegexPool:
    """Request-scoped, killable regex matcher processes (NF-2026-02508).

    CPython ``re`` cannot be interrupted in-thread, so every file is matched in
    a spawn process (one start method on every OS) and a file still running at
    its deadline is abandoned by terminating the pool -- a matcher deadline, not
    a task-worker kill. Results are consumed in input order, so rows equal a
    sequential scan. Processes start lazily on the first file and are always
    terminated and joined on exit. The process entry points live in the light
    ``source_graph_literal_index`` module: measured, a spawned matcher importing
    ``source_graph`` paid ~2.6 s of import per page, the light module ~0.5 s.
    """

    def __init__(self) -> None:
        self._pool: Any = None
        self._ready: Any = None
        self._config: tuple[str, bytes, int, int] | None = None
        self.workers = 0
        self.pools_started = 0

    def __enter__(self) -> "_BodygrepRegexPool":
        return self

    def __exit__(self, *exc_info: Any) -> None:
        self._discard()

    def configure(self, regex: _BodygrepRegex, limit: int) -> None:
        self._config = (
            regex.pattern, regex.required.encode("ascii"), max(1, int(limit)),
            _BODYGREP_SIGNATURE_CHARS,
        )

    def _discard(self) -> None:
        pool, ready = self._pool, self._ready
        self._pool = self._ready = None
        if pool is not None:
            pool.terminate()
            pool.join()
        if ready is not None:
            ready.close()
            ready.join_thread()

    def _start(self, candidate_count: int) -> Any:
        if self._config is None:
            raise SourceGraphError("bodygrep_regex_pool_unconfigured")
        workers = max(1, min(sgliteral.worker_count(), int(candidate_count)))
        context = multiprocessing.get_context("spawn")
        ready = context.Queue()
        try:
            pool = context.Pool(
                workers, initializer=sgliteral.regex_matcher_init,
                initargs=(*self._config, ready),
            )
        except (OSError, RuntimeError) as exc:
            ready.close()
            ready.join_thread()
            raise SourceGraphError(
                f"bodygrep_regex_pool_unavailable:{type(exc).__name__}"
            ) from exc
        self._pool, self._ready = pool, ready
        self.workers = max(self.workers, workers)
        self.pools_started += 1
        # Every process must be warm (imported and compiled) before a deadline
        # clock starts, or a slow spawn would read as a timed-out file.
        give_up = time.monotonic() + BODYGREP_REGEX_POOL_START_SECONDS
        for _ in range(workers):
            try:
                ready.get(timeout=max(0.0, give_up - time.monotonic()))
            except _QueueEmpty as exc:
                self._discard()
                raise SourceGraphError(
                    "bodygrep_regex_pool_unavailable:start_timeout>"
                    f"{BODYGREP_REGEX_POOL_START_SECONDS:g}s"
                ) from exc
        return pool

    def match(
        self, jobs: list[tuple[str, int]],
    ) -> Iterator[tuple[int, list[tuple[int, str]] | None]]:
        """Yield ``(index, rows)`` in input order; rows is None for a killed file."""

        start = 0
        finished = False
        try:
            while start < len(jobs):
                pool = self._pool if self._pool is not None else self._start(len(jobs) - start)
                results = pool.imap(sgliteral.regex_match_file, jobs[start:], chunksize=1)
                timed_out: int | None = None
                for index in range(start, len(jobs)):
                    # In-order dispatch: every earlier file is done, so this one
                    # is already running when its deadline clock starts.
                    try:
                        found = results.next(timeout=BODYGREP_REGEX_FILE_DEADLINE_SECONDS)
                    except multiprocessing.TimeoutError:
                        timed_out = index
                        break
                    except SourceGraphError:
                        raise
                    except Exception as exc:  # noqa: BLE001 - named, never a silent zero
                        raise SourceGraphError(
                            f"bodygrep_regex_worker_failed:{type(exc).__name__}"
                        ) from exc
                    yield index, found
                if timed_out is None:
                    break
                # The stuck process cannot be interrupted: drop the whole pool
                # and resume the rest of the batch on a fresh one.
                self._discard()
                yield timed_out, None
                start = timed_out + 1
            finished = True
        finally:
            if not finished:
                # A consumer that stopped early leaves queued work behind.
                self._discard()


class BodygrepRegexBatch:
    """One regex page's selected-but-unmatched files and its killed files.

    The page walk selects a file (counting it as scanned); ``flush`` matches the
    selection in file order and names what the page must un-count: every file
    its matcher killed and every file never consumed because the budget was
    reached first. A killed file is never "scanned with zero hits".
    """

    def __init__(self, regex: _BodygrepRegex, pool: _BodygrepRegexPool) -> None:
        self.regex = regex
        self.pool = pool
        # (file_path, absolute path, start_after, size) in walk order.
        self.pending: list[tuple[str, str, int, int]] = []
        self.skipped: list[str] = []

    def select(self, file_path: str, absolute: str, start_after: int, size: int) -> bool:
        """Queue one file; True when a full batch is due for ``flush``."""

        self.pending.append((file_path, absolute, start_after, size))
        return len(self.pending) >= BODYGREP_REGEX_BATCH_FILES

    def flush(
        self, matches: list[dict[str, Any]], budget: int, search_term: str,
    ) -> tuple[int, int, tuple[str, int] | None]:
        """Match the batch: ``(files, bytes)`` to un-count and where to stop.

        The stop point is the ``(file_path, line)`` the page cursor resumes
        after (the budget was reached, or too many files were killed), else None.
        """

        jobs = list(self.pending)
        self.pending.clear()
        files = size = 0

        def drop_rest(index: int) -> tuple[int, int]:
            rest = jobs[index + 1:]
            return files + len(rest), size + sum(job[3] for job in rest)

        for index, found in self.pool.match([(job[1], job[2]) for job in jobs]):
            job_path = jobs[index][0]
            if found is None:
                # Never "scanned with zero hits": un-counted and named.
                files, size = files + 1, size + jobs[index][3]
                self.skipped.append(job_path)
                if len(self.skipped) >= BODYGREP_REGEX_MAX_SKIPPED_FILES:
                    return (*drop_rest(index), (job_path, _BODYGREP_SKIP_ALL_LINES))
                continue
            for line_number, line in found:
                matches.append(_bodygrep_match_row(
                    job_path, search_term, "regex", line_number, line,
                ))
                if len(matches) >= budget:
                    # Resume inside this file past the last row returned; files
                    # selected after it were never consumed, so they rescan.
                    return (*drop_rest(index), (job_path, line_number))
        return files, size, None

    def payload_fields(self) -> dict[str, Any]:
        """Named, never a scanned zero: any skipped name makes the query incomplete."""

        fields: dict[str, Any] = {
            "regex_pattern": self.regex.pattern,
            "regex_files_skipped": list(self.skipped),
            "regex_file_deadline_seconds": BODYGREP_REGEX_FILE_DEADLINE_SECONDS,
            "regex_matcher_processes": self.pool.workers,
        }
        if self.regex.required:
            fields["regex_required_literal"] = self.regex.required
        return fields


def bodygrep_regex_batch(
    pattern: str, pool: _BodygrepRegexPool | None, budget: int,
) -> BodygrepRegexBatch:
    """Compile (or refuse by name) one page's pattern and configure its matchers."""

    regex = _bodygrep_regex_compile(pattern)
    if pool is None:
        raise SourceGraphError("bodygrep_regex_pool_unavailable:no_pool")
    pool.configure(regex, budget)
    return BodygrepRegexBatch(regex, pool)
