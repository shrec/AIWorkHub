"""NF-2026-01093: a ``read_roots`` card keeps the worker-read registry DBs readable.

After NF-2026-01089 granted ``.aiworkhub/project.json`` every worker Source
Graph call on a hosted Linux ``read_roots`` card failed with
``authority_source_graph_db_unreadable:unable to open database file``: Landlock
lets ``stat`` succeed but denies ``open`` on the canonical SQLite database, and
a WAL database also needs its runtime ``-wal``/``-shm`` siblings.

``_worker_authority_db_grants`` now grants, read-only, the parent directory of
each registry database the worker MCP reads (source_graph, universal, session,
transcript, memory, kb), never ``task_queue``, ``.aiworkhub`` or the repository,
with ``deny_read`` precedence and symlink refusal.  Every test is a pure
ruleset-construction test and runs on every OS.
"""

from __future__ import annotations

import importlib.util
import os
from pathlib import Path

import pytest

from aiworkhub import linux_read_roots as lrr
from aiworkhub.linux_kernel_abi import (
    LANDLOCK_ACCESS_FS_READ_DIR,
    LANDLOCK_ACCESS_FS_READ_FILE,
)
from aiworkhub.repository_state import (
    HUB_DIRNAME,
    RepositoryStateError,
    bootstrap_repository,
)
from aiworkhub.storage_registry import (
    CANONICAL_DATABASES,
    StorageRegistryError,
    load_storage_registry,
)

READ_FILE = LANDLOCK_ACCESS_FS_READ_FILE
READ_DIR = LANDLOCK_ACCESS_FS_READ_DIR
READ_ONLY = READ_FILE | READ_DIR


def _load_nf01089():
    """The NF-2026-01089 layout and rule helpers, imported rather than copied."""
    path = Path(__file__).with_name("test_read_roots_project_manifest_nf01089.py")
    spec = importlib.util.spec_from_file_location("_nf01089_helpers", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


nf01089 = _load_nf01089()
account_home = nf01089.account_home
_real = nf01089._real
_covering = nf01089._covering
_allow = nf01089._allow
_launch_rules = nf01089._launch_rules

_CANONICAL = {item["id"]: item["canonical_path"] for item in CANONICAL_DATABASES}
_WORKER_IDS = ("source_graph", "universal", "session", "transcript", "memory", "kb")


def _db(lay, db_id: str) -> Path:
    return lay.repo / HUB_DIRNAME / _CANONICAL[db_id]


def _sidecars(db: Path) -> tuple[Path, Path, Path]:
    return db, db.with_name(db.name + "-wal"), db.with_name(db.name + "-shm")


def _hosted(tmp_path: Path):
    """The NF-2026-01089 layout with a real manifest, registry and every DB."""
    lay = nf01089._layout(tmp_path)
    lay.manifest.unlink()
    lay.storage.unlink()
    bootstrap_repository(lay.repo, env={})
    for db_id in _CANONICAL:
        db = _db(lay, db_id)
        db.parent.mkdir(parents=True, exist_ok=True)
        for path in _sidecars(db):
            path.write_bytes(b"SQLite format 3\x00")
    return lay


def _remove_dir(directory: Path) -> None:
    for child in directory.iterdir():
        child.unlink()
    directory.rmdir()


def test_worker_db_ids_are_registry_ids_and_exclude_task_queue():
    assert set(lrr.WORKER_READ_AUTHORITY_DB_IDS) == set(_WORKER_IDS)
    assert set(lrr.WORKER_READ_AUTHORITY_DB_IDS) <= set(_CANONICAL)
    assert "task_queue" not in lrr.WORKER_READ_AUTHORITY_DB_IDS


def test_allow_set_grants_worker_db_directories_only(tmp_path, account_home):
    lay = _hosted(tmp_path)
    allow = _allow(lay)
    for db_id in _WORKER_IDS:
        assert _real(_db(lay, db_id).parent) in allow, db_id
    assert _real(_db(lay, "task_queue").parent) not in allow
    for broader in (lay.repo, lay.repo / HUB_DIRNAME, lay.repo / HUB_DIRNAME / "config"):
        assert _real(broader) not in allow, broader
    # The NF-2026-01089 file grant still holds.
    assert _real(lay.repo / HUB_DIRNAME / "project.json") in allow


def test_ruleset_reads_db_and_runtime_sidecars_read_only(tmp_path, account_home, monkeypatch):
    lay = _hosted(tmp_path)
    rules = _launch_rules(lay, tmp_path, monkeypatch)
    for db_id in _WORKER_IDS:
        db = _db(lay, db_id)
        for path in _sidecars(db):
            hits = _covering(path, rules, READ_FILE)
            assert hits, (db_id, path)
            assert all(rights & ~READ_ONLY == 0 for _rule, rights in hits), hits
        assert _covering(db.parent, rules, READ_DIR), db_id
    # A sidecar the hub creates after launch is still beneath the granted dir.
    late = _db(lay, "source_graph")
    assert _covering(late.with_name(late.name + "-journal"), rules, READ_FILE)
    # task_queue, .aiworkhub itself, its runtime and the repo root stay closed.
    assert not _covering(_db(lay, "task_queue"), rules, READ_FILE)
    for directory in (lay.repo, lay.repo / HUB_DIRNAME):
        assert not _covering(directory, rules, READ_DIR), directory
    for hidden in (lay.runtime_file, lay.other_hub_file, lay.checkout_file):
        assert not _covering(hidden, rules, READ_FILE), hidden
    hub = os.path.normcase(_real(lay.repo / HUB_DIRNAME))
    for rule_path, rights in rules:
        if os.path.normcase(rule_path).startswith(hub):
            assert rights & ~READ_ONLY == 0, (rule_path, rights)


@pytest.mark.parametrize(
    "glob, denied",
    [
        (".aiworkhub/source_graph/**", ("source_graph", "universal")),
        (".aiworkhub/source_graph", ("source_graph", "universal")),
        (".aiworkhub/kb/knowledge.sqlite-wal", ("kb",)),
        (".aiworkhub/memory/memory.sqlite", ("memory",)),
        (".aiworkhub/**", _WORKER_IDS),
    ],
)
def test_deny_read_wins_over_db_directory_grant(tmp_path, account_home, glob, denied):
    lay = _hosted(tmp_path)
    allow = _allow(lay, deny_read=[glob])
    for db_id in ("source_graph", "universal", "memory", "kb"):
        directory = _real(_db(lay, db_id).parent)
        if db_id in denied:
            assert directory not in allow, (glob, db_id)
        else:
            assert directory in allow, (glob, db_id)


def test_unloadable_registry_grants_no_db_directory(tmp_path, account_home):
    lay = _hosted(tmp_path)
    (lay.repo / HUB_DIRNAME / "config" / "storage.json").write_text("{}", encoding="utf-8")
    allow = _allow(lay)
    for db_id in _WORKER_IDS:
        assert _real(_db(lay, db_id).parent) not in allow, db_id


def test_missing_db_directory_is_not_granted(tmp_path, account_home):
    lay = _hosted(tmp_path)
    kb_dir = _db(lay, "kb").parent
    _remove_dir(kb_dir)
    allow = _allow(lay)
    assert _real(kb_dir) not in allow
    assert _real(_db(lay, "memory").parent) in allow


def test_symlinked_db_directory_is_never_granted(tmp_path, account_home):
    lay = _hosted(tmp_path)
    kb_dir = _db(lay, "kb").parent
    outside = tmp_path / "outside" / "kb"
    outside.mkdir(parents=True)
    (outside / "knowledge.sqlite").write_bytes(b"SQLite format 3\x00")
    _remove_dir(kb_dir)
    try:
        kb_dir.symlink_to(outside, target_is_directory=True)
    except (OSError, NotImplementedError) as exc:
        pytest.skip(f"symlink creation unavailable: {type(exc).__name__}")
    allow = _allow(lay)
    assert _real(outside) not in allow
    assert str(kb_dir) not in allow
    # NF-2026-01098: storage_registry._ensure_relative_safe refuses a symlinked
    # component on every OS, so the registry is unloadable and every grant fails closed.
    with pytest.raises((RepositoryStateError, StorageRegistryError)):
        load_storage_registry(os.path.realpath(lay.repo))
    for db_id in _WORKER_IDS:
        assert _real(_db(lay, db_id).parent) not in allow, db_id


def test_bubblewrap_branch_gets_no_db_directory(tmp_path, account_home):
    lay = _hosted(tmp_path)
    allow, dropped = lrr.read_allow_set(
        worktree=lay.worktree,
        repo=lay.repo,
        read_roots=[str(lay.card)],
        worker_argv=["bwrap", "--ro-bind", "/usr", "/usr", "--", "claude"],
        backend="bubblewrap",
    )
    assert dropped == []
    for db_id in _WORKER_IDS:
        assert _real(_db(lay, db_id).parent) not in allow, db_id


def test_deny_read_on_other_file_in_db_directory_blocks_grant(tmp_path, account_home):
    """Landlock cannot carve a deny inside a granted directory: refuse the dir."""
    lay = _hosted(tmp_path)
    sessions = lay.repo / HUB_DIRNAME / "sessions"
    sessions.mkdir(parents=True, exist_ok=True)
    (sessions / "transcript_graph.sqlite").write_bytes(b"SQLite format 3\x00")
    assert _db(lay, "session").parent == sessions
    allow = _allow(lay, deny_read=[".aiworkhub/sessions/transcript_graph.sqlite"])
    assert _real(sessions) not in allow
    assert _real(_db(lay, "kb").parent) in allow


def test_deny_read_on_future_file_in_db_directory_blocks_grant(tmp_path, account_home):
    lay = _hosted(tmp_path)
    source_graph = lay.repo / HUB_DIRNAME / "source_graph"
    assert _db(lay, "source_graph").parent == source_graph
    assert not (source_graph / "future.json").exists()
    allow = _allow(lay, deny_read=[".aiworkhub/source_graph/future.json"])
    assert _real(source_graph) not in allow
    assert _real(_db(lay, "kb").parent) in allow


def test_unrelated_deny_read_keeps_db_directory_grants(tmp_path, account_home):
    lay = _hosted(tmp_path)
    allow = _allow(lay, deny_read=["secrets/**", ".aiworkhub/config/private.json"])
    for db_id in _WORKER_IDS:
        assert _real(_db(lay, db_id).parent) in allow, db_id
