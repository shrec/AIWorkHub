"""Request-scoped memo for ``core.repo_root()`` (NF-2026-02775).

One dashboard snapshot called ``core.repo_root()`` 14 times, and every
repo-neutral call re-ran the implicit Codex route discovery (process-tree
enumeration plus a known-repository scan). Inside :func:`repo_root_scope` the
first resolved root is reused by every later ``core.repo_root()`` call in the
same context.

Contract:

* Outside a scope nothing is cached: every call resolves afresh, so a
  repository switch can never observe a stale root (no TTL cache).
* The memo is bounded to one value per scope and dies with the scope.
* Nested scopes reuse the outer memo; only the outermost scope owns it.
* Leaving the outermost scope, normally or by exception, resets the
  ``ContextVar`` token, so nothing leaks into the next unscoped call.
* A resolution that raises stores nothing; the next call resolves again.
* Threads that do not copy the caller's context (for example a plain
  ``ThreadPoolExecutor.submit``) see no scope and resolve unscoped, which is
  the unchanged pre-scope behaviour. The dashboard read pool submits each read
  through ``contextvars.copy_context().run`` so its threads share the memo.

This module has no intra-package imports so ``core`` can import it freely.
"""

from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path
from threading import RLock
from typing import Iterator

__all__ = ["RepoRootMemo", "current_memo", "repo_root_scope"]


class RepoRootMemo:
    """Mutable single-value holder shared by every call inside one scope.

    ``hits``/``misses`` measure how often the memo saved a resolution.
    ``lock`` makes the first resolution single-flight across threads that
    share the scope (re-entrant in case resolution itself calls back).
    """

    __slots__ = ("value", "routed", "hits", "misses", "lock")

    def __init__(self) -> None:
        self.lock = RLock()
        self.value: Path | None = None
        # True when ``value`` came from the live Codex route rather than the
        # process-cwd fallback, so binding-source reporting needs no re-probe.
        self.routed = False
        self.hits = 0
        self.misses = 0

    def lookup(self) -> Path | None:
        """Return the memoized root (counting a hit) or ``None`` (counting a miss)."""
        if self.value is None:
            self.misses += 1
            return None
        self.hits += 1
        return self.value

    def store(self, root: Path, *, routed: bool) -> None:
        """Remember the first successfully resolved root for this scope."""
        if self.value is None:
            self.value = root
            self.routed = routed


_REPO_ROOT_MEMO: ContextVar[RepoRootMemo | None] = ContextVar("aiworkhub_repo_root_memo", default=None)


def current_memo() -> RepoRootMemo | None:
    """Return the active scope's memo, or ``None`` when no scope is active."""
    return _REPO_ROOT_MEMO.get()


@contextmanager
def repo_root_scope() -> Iterator[RepoRootMemo]:
    """Reuse the first ``core.repo_root()`` result for the rest of this scope.

    A nested scope yields the outer memo and resets nothing on exit.
    """
    outer = _REPO_ROOT_MEMO.get()
    if outer is not None:
        yield outer
        return
    memo = RepoRootMemo()
    token = _REPO_ROOT_MEMO.set(memo)
    try:
        yield memo
    finally:
        _REPO_ROOT_MEMO.reset(token)
