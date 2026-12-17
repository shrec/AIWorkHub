"""NF-2026-02775: one dashboard snapshot resolves the repository root once.

``core.repo_root()`` was called 14 times per ``snapshot_view`` and every
repo-neutral call re-ran ``core._implicit_codex_repository_root`` (process-tree
enumeration plus a known-repository scan). These tests pin that

* one ``snapshot_view()`` invokes the implicit resolver at most once,
* outside a scope every ``repo_root()`` call still resolves afresh,
* a scoped value equals the unscoped one and an exception leaves no memo,
* nested scopes reuse the outer memo, and
* a failed resolution or an explicit binding is never memoized.
"""

from __future__ import annotations

import threading
import time
import traceback
from pathlib import Path
from typing import Iterator

import pytest

from aiworkhub import core, dashboard, dashboard_mcp_app, repo_root_scope, task_store


class _Counter:
    def __init__(self, root: Path | None) -> None:
        self.root = root
        self.calls = 0
        self.sites: list[str] = []

    def __call__(self) -> Path | None:
        self.calls += 1
        frames = traceback.extract_stack(limit=6)[:-1]
        self.sites.append(
            threading.current_thread().name + ": " + " <- ".join(f"{f.name}:{f.lineno}" for f in reversed(frames))
        )
        return self.root


@pytest.fixture
def repo_neutral(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    """Make ``repo_root()`` take the implicit-resolution path (fail closed otherwise)."""
    root = (tmp_path / "repo").resolve()
    root.mkdir()
    monkeypatch.delenv("AIWORKHUB_REPO_ROOT", raising=False)
    monkeypatch.delenv("AIWORKHUB_REPO", raising=False)
    monkeypatch.setattr(core, "_PROCESS_REPO_ROOT_OVERRIDE", None)
    assert repo_root_scope.current_memo() is None
    return root


def _patch_resolver(monkeypatch: pytest.MonkeyPatch, root: Path | None) -> _Counter:
    counter = _Counter(root)
    monkeypatch.setattr(core, "_implicit_codex_repository_root", counter)
    return counter


def test_unscoped_repo_root_resolves_on_every_call(monkeypatch: pytest.MonkeyPatch, repo_neutral: Path) -> None:
    counter = _patch_resolver(monkeypatch, repo_neutral)
    results = [core.repo_root() for _ in range(4)]
    assert results == [repo_neutral] * 4
    assert counter.calls == 4
    assert repo_root_scope.current_memo() is None


def test_scoped_value_equals_unscoped_and_resolves_once(monkeypatch: pytest.MonkeyPatch, repo_neutral: Path) -> None:
    counter = _patch_resolver(monkeypatch, repo_neutral)
    unscoped = core.repo_root()
    assert counter.calls == 1
    with repo_root_scope.repo_root_scope() as memo:
        scoped = [core.repo_root() for _ in range(5)]
    assert scoped == [unscoped] * 5
    assert counter.calls == 2
    assert (memo.hits, memo.misses) == (4, 1)
    assert repo_root_scope.current_memo() is None


def test_exception_inside_scope_leaves_no_memo(monkeypatch: pytest.MonkeyPatch, repo_neutral: Path) -> None:
    counter = _patch_resolver(monkeypatch, repo_neutral)
    with pytest.raises(RuntimeError, match="boom"):
        with repo_root_scope.repo_root_scope():
            assert core.repo_root() == repo_neutral
            raise RuntimeError("boom")
    assert counter.calls == 1
    assert repo_root_scope.current_memo() is None
    other = repo_neutral.parent / "other"
    counter.root = other
    assert core.repo_root() == other
    assert counter.calls == 2


def test_nested_scopes_reuse_the_outer_memo(monkeypatch: pytest.MonkeyPatch, repo_neutral: Path) -> None:
    counter = _patch_resolver(monkeypatch, repo_neutral)
    with repo_root_scope.repo_root_scope() as outer:
        assert core.repo_root() == repo_neutral
        with repo_root_scope.repo_root_scope() as inner:
            assert inner is outer
            assert core.repo_root() == repo_neutral
        assert repo_root_scope.current_memo() is outer
        assert core.repo_root() == repo_neutral
    assert counter.calls == 1
    assert repo_root_scope.current_memo() is None


def test_failed_resolution_is_not_memoized(monkeypatch: pytest.MonkeyPatch, repo_neutral: Path) -> None:
    counter = _patch_resolver(monkeypatch, None)
    attempts = {"n": 0}

    def flaky_fallback(*, require_manifest: bool) -> Path:
        attempts["n"] += 1
        if attempts["n"] == 1:
            raise RuntimeError("repository_root_unresolved")
        return repo_neutral

    monkeypatch.setattr(core.repository_state, "resolve_repository_root", flaky_fallback)
    with repo_root_scope.repo_root_scope() as memo:
        with pytest.raises(RuntimeError, match="repository_root_unresolved"):
            core.repo_root()
        assert memo.value is None
        assert core.repo_root() == repo_neutral
        assert core.repo_root() == repo_neutral
    assert counter.calls == 2
    assert attempts["n"] == 2


def test_explicit_bindings_bypass_the_memo(monkeypatch: pytest.MonkeyPatch, repo_neutral: Path) -> None:
    counter = _patch_resolver(monkeypatch, repo_neutral)
    switched = (repo_neutral.parent / "switched").resolve()
    with repo_root_scope.repo_root_scope():
        assert core.repo_root() == repo_neutral
        # A process-local manager switch mid-scope is honoured, never shadowed.
        monkeypatch.setattr(core, "_PROCESS_REPO_ROOT_OVERRIDE", switched)
        assert core.repo_root() == switched
    assert counter.calls == 1


@pytest.fixture
def fresh_read_pool(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Force a private multi-worker dashboard read pool, whatever the host core count."""
    monkeypatch.setattr(dashboard, "_snapshot_read_worker_limit", lambda: 4)
    monkeypatch.setattr(dashboard, "_SNAPSHOT_READ_POOL", None)
    yield
    pool = dashboard._SNAPSHOT_READ_POOL
    if pool is not None:
        pool.shutdown(wait=True)


def test_parallel_snapshot_reads_share_the_scope_memo(
    monkeypatch: pytest.MonkeyPatch, repo_neutral: Path, fresh_read_pool: None
) -> None:
    counter = _patch_resolver(monkeypatch, repo_neutral)
    threads: list[str] = []
    threads_lock = threading.Lock()

    def read() -> Path:
        with threads_lock:
            threads.append(threading.current_thread().name)
        return core.repo_root()

    operations = {f"read{i}": ("test", read, None) for i in range(3)}

    # Control: unscoped pool reads still resolve on every call.
    errors: list[dict[str, str]] = []
    assert dashboard._parallel_snapshot_reads(operations, errors) == {key: repo_neutral for key in operations}
    assert errors == []
    assert counter.calls == 3

    counter.calls = 0
    threads.clear()
    with repo_root_scope.repo_root_scope() as memo:
        assert core.repo_root() == repo_neutral
        results = dashboard._parallel_snapshot_reads(operations, errors)
    assert errors == []
    assert results == {key: repo_neutral for key in operations}
    # Pool threads inherited the scope: the one resolution is the caller's.
    assert len(threads) == 3
    assert all(name.startswith("aiworkhub-dashboard-read") for name in threads), threads
    assert counter.calls == 1, "\n".join(counter.sites)
    assert memo.hits == 3
    assert repo_root_scope.current_memo() is None


def test_concurrent_first_misses_in_pool_threads_resolve_once(
    monkeypatch: pytest.MonkeyPatch, repo_neutral: Path, fresh_read_pool: None
) -> None:
    counter = _patch_resolver(monkeypatch, repo_neutral)
    start = threading.Barrier(4)

    def slow_resolver() -> Path | None:
        time.sleep(0.05)  # widen the window in which other readers could miss
        return counter()

    monkeypatch.setattr(core, "_implicit_codex_repository_root", slow_resolver)

    def read() -> Path:
        start.wait(timeout=10)
        return core.repo_root()

    operations = {f"read{i}": ("test", read, None) for i in range(4)}
    errors: list[dict[str, str]] = []
    with repo_root_scope.repo_root_scope() as memo:
        # No caller-thread priming: the first resolution happens in the pool.
        results = dashboard._parallel_snapshot_reads(operations, errors)
    assert errors == []
    assert results == {key: repo_neutral for key in operations}
    assert counter.calls == 1, "\n".join(counter.sites)
    assert (memo.hits, memo.misses) == (3, 1)


def test_snapshot_view_resolves_the_implicit_root_at_most_once(
    monkeypatch: pytest.MonkeyPatch, repo_neutral: Path, tmp_path: Path, fresh_read_pool: None
) -> None:
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setenv("AIWORKHUB_REPO_ROOT", str(repo_neutral))
    assert task_store.initialize_repository(repo_neutral)["ok"]
    monkeypatch.delenv("AIWORKHUB_REPO_ROOT")
    monkeypatch.chdir(repo_neutral)
    dashboard_mcp_app._SNAPSHOT_BUILD_CACHE.clear()
    counter = _patch_resolver(monkeypatch, repo_neutral)

    result = dashboard_mcp_app.snapshot_view(full=True)

    assert isinstance(result, dict) and result
    # Non-vacuous: the repo-neutral path really resolved, exactly once.
    assert counter.calls == 1, "\n".join(counter.sites)
    assert repo_root_scope.current_memo() is None
    assert core.repo_root() == repo_neutral
    assert counter.calls == 2
