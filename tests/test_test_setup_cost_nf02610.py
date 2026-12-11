"""NF-2026-02610: per-test setup, not test logic, dominated pytest workers.

py-spy on slot-holding workers: ``_require_ready -> storage_readiness ->
_storage_readiness_full`` (inspect_repository lstat walk + load_storage_registry)
was up to ~50% of the main thread, because the readiness memo stored only after
two identical fingerprinted checks and nearly every test builds a fresh repo;
SQLite schema DDL per fresh database was another ~20%.

Pinned here:

* a second open of an unchanged, freshly initialised repository skips the full
  readiness walk (counted as ``inspect_repository`` calls), while any changed,
  missing or unknown input still runs the full check;
* a store created from the per-process schema template has the same
  ``sqlite_master`` rows and persistent pragmas as one created by DDL, and a
  template whose digest or bytes do not match falls back to DDL;
* ``test_metric_baseline`` / ``test_metric_delta`` run one fixed workload with
  the fast paths bypassed / enabled and each print one AIWORKHUB_METRIC line.
"""

from __future__ import annotations

import json
import os
import shutil
import sqlite3
import sys
import time
from pathlib import Path

import pytest

_SRC = Path(__file__).resolve().parents[1] / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from aiworkhub import task_store  # noqa: E402

# Fixed representative workload: each store is initialised, then opened the way
# a test body does (a few get_task / storage_readiness calls).
_WORKLOAD_STORES = 8
_WORKLOAD_GET_TASK_CALLS = 3
_WORKLOAD_READINESS_CALLS = 2

_PERSISTENT_PRAGMAS = ("user_version", "application_id", "page_size", "auto_vacuum", "encoding", "journal_mode")


@pytest.fixture(autouse=True)
def _clean_state():
    task_store.reset_storage_readiness_cache()
    task_store.reset_schema_templates()
    yield
    task_store.reset_storage_readiness_cache()
    task_store.reset_schema_templates()


def _count_inspections(monkeypatch: pytest.MonkeyPatch) -> list[object]:
    calls: list[object] = []
    real = task_store.inspect_repository

    def counting(root):
        calls.append(root)
        return real(root)

    monkeypatch.setattr(task_store, "inspect_repository", counting)
    return calls


def _fresh_repo(parent: Path, name: str = "repo") -> Path:
    repo = parent / name
    repo.mkdir()
    result = task_store.initialize_repository(repo)
    assert result["ok"], result
    return repo


def _schema_facts(path: Path) -> dict[str, object]:
    # A plain connection: these reads change no content, and a read-only open
    # of a WAL-mode store without its -shm sidecar is refused by SQLite.
    conn = sqlite3.connect(str(path))
    try:
        rows = conn.execute(
            "SELECT type, name, tbl_name, rootpage, sql FROM sqlite_master ORDER BY type, name"
        ).fetchall()
        pragmas = {name: conn.execute(f"PRAGMA {name}").fetchone()[0] for name in _PERSISTENT_PRAGMAS}
        quick = conn.execute("PRAGMA quick_check").fetchone()[0]
    finally:
        conn.close()
    return {"sqlite_master": rows, "pragmas": pragmas, "quick_check": quick}


def _auxiliary_paths(repo: Path) -> dict[str, Path]:
    registry = json.loads((repo / ".aiworkhub" / "config" / "storage.json").read_text(encoding="utf-8"))
    paths: dict[str, Path] = {}
    for entry in registry["databases"]:
        if entry.get("id") == "task_queue":
            continue
        paths[str(entry["id"])] = (repo / task_store.HUB_DIRNAME / str(entry["canonical_durable_path"])).resolve()
    return paths


# ---------------------------------------------------------------------------
# (a) readiness memo hits on the first repeat of an unchanged fresh repository
# ---------------------------------------------------------------------------


def test_second_open_of_a_fresh_repository_skips_the_readiness_walk(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _fresh_repo(tmp_path)
    inspections = _count_inspections(monkeypatch)

    assert task_store.storage_readiness(repo).ready
    assert task_store.get_task(repo, "absent") is None
    assert task_store.canonical_db_path(repo).is_file()

    assert inspections == [], "an unchanged fresh store is served from the memo"


def _append_newline(path: Path) -> None:
    path.write_bytes(path.read_bytes() + b"\n")


def _replace_database(path: Path) -> None:
    copy = path.with_name(path.name + ".nf02610-copy")
    shutil.copyfile(path, copy)
    os.replace(copy, path)


@pytest.mark.parametrize("which", ["registry", "manifest", "database"])
def test_a_changed_readiness_input_after_init_runs_the_full_check(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, which: str
) -> None:
    repo = _fresh_repo(tmp_path)
    readiness = task_store.storage_readiness(repo)
    targets = {
        "registry": (repo / ".aiworkhub" / "config" / "storage.json", _append_newline),
        "manifest": (Path(task_store.inspect_repository(repo).manifest_path), _append_newline),
        "database": (Path(readiness.canonical_db), _replace_database),
    }
    inspections = _count_inspections(monkeypatch)
    path, mutate = targets[which]
    mutate(path)

    assert task_store.storage_readiness(repo).ready
    assert len(inspections) == 1, f"a changed {which} must force the full check"


def test_a_missing_input_after_init_fails_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _fresh_repo(tmp_path)
    db = Path(task_store.storage_readiness(repo).canonical_db)
    inspections = _count_inspections(monkeypatch)
    db.unlink()

    for expected in (1, 2):
        readiness = task_store.storage_readiness(repo)
        assert not readiness.ready
        assert readiness.reason == "canonical_db_missing"
        assert len(inspections) == expected, "a not-ready store is re-checked every call"


def test_unknown_seeded_inputs_never_memoize_on_their_own(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _fresh_repo(tmp_path)
    task_store.reset_storage_readiness_cache()
    bogus = tuple(str(tmp_path / f"unknown-{index}") for index in range(3))
    task_store._seed_readiness_inputs(repo, bogus)
    inspections = _count_inspections(monkeypatch)

    assert task_store.storage_readiness(repo).ready
    assert len(inspections) == 1
    assert str(repo.resolve()) not in task_store._READINESS_MEMO, "unstattable inputs are a miss"
    assert task_store.storage_readiness(repo).ready
    assert len(inspections) == 2, "only a bracket over the real inputs memoizes"
    assert task_store.storage_readiness(repo).ready
    assert len(inspections) == 2


def test_fast_paths_off_is_the_pre_fix_behaviour(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(task_store, "_SETUP_FAST_PATHS", False)
    repo = _fresh_repo(tmp_path)
    inspections = _count_inspections(monkeypatch)

    assert task_store.storage_readiness(repo).ready
    assert len(inspections) == 1
    assert task_store.storage_readiness(repo).ready
    assert len(inspections) == 1
    assert task_store.schema_template_stats() == {"hits": 0, "misses": 0, "builds": 0, "fallbacks": 0}


def test_reset_still_clears_the_seeded_inputs(tmp_path: Path) -> None:
    repo = _fresh_repo(tmp_path)
    assert str(repo.resolve()) in task_store._READINESS_PATHS
    task_store.reset_storage_readiness_cache()
    assert not task_store._READINESS_PATHS
    assert not task_store._READINESS_MEMO


# ---------------------------------------------------------------------------
# (b) schema init from a per-process template
# ---------------------------------------------------------------------------


def _ddl_store(path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    with monkeypatch.context() as patch:
        patch.setattr(task_store, "_SETUP_FAST_PATHS", False)
        task_store._atomic_init_schema(path)
    return path


def test_template_store_matches_a_ddl_store(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ddl = _ddl_store(tmp_path / "ddl" / "task_queue.sqlite", monkeypatch)
    assert task_store.schema_template_stats()["builds"] == 0

    task_store._atomic_init_schema(tmp_path / "first" / "task_queue.sqlite")
    assert task_store.schema_template_stats()["builds"] == 1
    copied = tmp_path / "copied" / "task_queue.sqlite"
    task_store._atomic_init_schema(copied)
    assert task_store.schema_template_stats()["hits"] == 1

    facts = _schema_facts(copied)
    assert facts == _schema_facts(ddl)
    assert facts["quick_check"] == "ok"
    assert task_store._schema_ok(copied)
    assert not list(copied.parent.glob("*.tmp")), "no template temp file is left behind"


def test_template_digest_mismatch_falls_back_to_ddl(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ddl = _ddl_store(tmp_path / "ddl" / "task_queue.sqlite", monkeypatch)
    task_store._atomic_init_schema(tmp_path / "first" / "task_queue.sqlite")
    digest, builders, data, data_sha = task_store._SCHEMA_TEMPLATES["task_queue"]
    task_store._SCHEMA_TEMPLATES["task_queue"] = ("0" * 64, builders, data, data_sha)

    fallback = tmp_path / "fallback" / "task_queue.sqlite"
    task_store._atomic_init_schema(fallback)
    stats = task_store.schema_template_stats()
    assert stats["hits"] == 0 and stats["misses"] >= 1
    assert stats["builds"] == 2, "the DDL ran and rebuilt the template"
    assert task_store._SCHEMA_TEMPLATES["task_queue"][0] == digest
    assert _schema_facts(fallback) == _schema_facts(ddl)


def test_template_bytes_mismatch_falls_back_to_ddl(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ddl = _ddl_store(tmp_path / "ddl" / "task_queue.sqlite", monkeypatch)
    task_store._atomic_init_schema(tmp_path / "first" / "task_queue.sqlite")
    digest, builders, data, data_sha = task_store._SCHEMA_TEMPLATES["task_queue"]
    task_store._SCHEMA_TEMPLATES["task_queue"] = (digest, builders, b"\x00" + data[1:], data_sha)

    fallback = tmp_path / "fallback" / "task_queue.sqlite"
    task_store._atomic_init_schema(fallback)
    stats = task_store.schema_template_stats()
    assert stats["hits"] == 0 and stats["fallbacks"] == 1 and stats["builds"] == 2
    assert _schema_facts(fallback) == _schema_facts(ddl)


def test_a_changed_schema_text_is_a_template_miss(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    task_store._atomic_init_schema(tmp_path / "first" / "task_queue.sqlite")
    monkeypatch.setattr(task_store, "EVENT_INDEX_SCHEMA", task_store.EVENT_INDEX_SCHEMA + "\n")
    task_store._atomic_init_schema(tmp_path / "second" / "task_queue.sqlite")
    stats = task_store.schema_template_stats()
    # One miss for the cold first store, one for the changed schema digest.
    assert stats["hits"] == 0 and stats["misses"] == 2 and stats["builds"] == 2


def test_a_failed_template_copy_falls_back_to_ddl(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ddl = _ddl_store(tmp_path / "ddl" / "task_queue.sqlite", monkeypatch)
    task_store._atomic_init_schema(tmp_path / "first" / "task_queue.sqlite")
    real_fsync = os.fsync

    def failing_fsync(fd: int) -> None:
        raise OSError("nf02610 injected fsync failure")

    monkeypatch.setattr(task_store.os, "fsync", failing_fsync)
    fallback = tmp_path / "fallback" / "task_queue.sqlite"
    task_store._atomic_init_schema(fallback)
    monkeypatch.setattr(task_store.os, "fsync", real_fsync)

    assert task_store.schema_template_stats()["fallbacks"] == 1
    assert _schema_facts(fallback) == _schema_facts(ddl)
    assert not list(fallback.parent.glob("*.tmp"))


def test_auxiliary_stores_from_templates_match_ddl_stores(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with monkeypatch.context() as patch:
        patch.setattr(task_store, "_SETUP_FAST_PATHS", False)
        ddl_repo = _fresh_repo(tmp_path, "ddl")
    _fresh_repo(tmp_path, "first")
    copied_repo = _fresh_repo(tmp_path, "copied")
    assert task_store.schema_template_stats()["hits"] >= 1

    ddl_paths = _auxiliary_paths(ddl_repo)
    copied_paths = _auxiliary_paths(copied_repo)
    assert ddl_paths and set(ddl_paths) == set(copied_paths)
    for db_id, path in ddl_paths.items():
        assert _schema_facts(copied_paths[db_id]) == _schema_facts(path), db_id
    ddl_db = Path(task_store.storage_readiness(ddl_repo).canonical_db)
    copied_db = Path(task_store.storage_readiness(copied_repo).canonical_db)
    assert _schema_facts(copied_db)["sqlite_master"] == _schema_facts(ddl_db)["sqlite_master"]


def test_a_template_copy_never_clobbers_an_existing_store(tmp_path: Path) -> None:
    # A store another opener created between the exists-check and the publish
    # is kept: the copy refuses and the caller repairs that store with the DDL.
    task_store._initialize_auxiliary_schema("source_graph", tmp_path / "first.sqlite")
    task_store._initialize_auxiliary_schema("source_graph", tmp_path / "second.sqlite")
    assert task_store.schema_template_stats()["hits"] >= 1
    key = task_store._auxiliary_template_key("source_graph")
    assert key is not None
    existing = tmp_path / "existing.sqlite"
    existing.write_bytes(b"another opener's store")
    assert task_store._copy_schema_template("auxiliary:source_graph", key, existing) is False
    assert existing.read_bytes() == b"another opener's store"
    assert [p.name for p in tmp_path.iterdir() if p.suffix == ".tmp"] == []


def test_a_filesystem_without_hard_links_stops_template_copies(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # One failed publish, not one per store: later fresh stores skip the
    # template build and the doomed write+fsync and run the DDL directly.
    def no_links(src, dst):
        raise OSError("nf02610 injected: hard links unsupported")

    monkeypatch.setattr(task_store.os, "link", no_links)
    for name in ("first", "second", "third"):
        task_store._initialize_auxiliary_schema("source_graph", tmp_path / f"{name}.sqlite")
    stats = task_store.schema_template_stats()
    assert stats["builds"] == 1 and stats["fallbacks"] == 1 and stats["hits"] == 0, stats
    assert [p.name for p in tmp_path.iterdir() if p.suffix == ".tmp"] == []
    task_store.reset_schema_templates()
    assert task_store._SCHEMA_TEMPLATE_COPY_FAILED is False


# ---------------------------------------------------------------------------
# Measurement. Sequential by design (measured exception): every store's setup
# takes the same cross-process db_writer lease, so a pool would only measure
# lease contention, not setup cost.
# ---------------------------------------------------------------------------


def _run_workload(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, fast: bool) -> dict[str, object]:
    # Warm imports and lazily-built module state outside the timed section,
    # with the fast paths off so the timed section starts with no template.
    with monkeypatch.context() as patch:
        patch.setattr(task_store, "_SETUP_FAST_PATHS", False)
        _fresh_repo(tmp_path, "warmup")
    task_store.reset_storage_readiness_cache()
    task_store.reset_schema_templates()
    monkeypatch.setattr(task_store, "_SETUP_FAST_PATHS", fast)

    open_inspections = 0
    started = time.perf_counter()
    for index in range(_WORKLOAD_STORES):
        repo = tmp_path / f"store-{index}"
        repo.mkdir()
        assert task_store.initialize_repository(repo)["ok"]
        with monkeypatch.context() as patch:
            calls: list[object] = []
            real = task_store.inspect_repository

            def counting(root, _calls=calls, _real=real):
                _calls.append(root)
                return _real(root)

            patch.setattr(task_store, "inspect_repository", counting)
            for call in range(_WORKLOAD_GET_TASK_CALLS):
                assert task_store.get_task(repo, f"absent-{call}") is None
            for _ in range(_WORKLOAD_READINESS_CALLS):
                assert task_store.storage_readiness(repo).ready
            open_inspections += len(calls)
    wall = time.perf_counter() - started
    return {
        "metric": "nf02610_test_setup_cost",
        "variant": "delta" if fast else "baseline",
        "stores": _WORKLOAD_STORES,
        "wall_seconds": round(wall, 6),
        "per_store_setup_seconds": round(wall / _WORKLOAD_STORES, 6),
        "open_inspect_repository_calls": open_inspections,
        "schema_template": task_store.schema_template_stats(),
    }


def _emit(record: dict[str, object]) -> None:
    # The performance gate reads a non-empty string "unit" and a finite,
    # non-negative numeric "value"; value is the wall time (lower is better).
    payload = dict(record)
    payload["unit"] = "seconds"
    payload["value"] = float(record["wall_seconds"])  # type: ignore[arg-type]
    payload["direction"] = "lower"
    print("AIWORKHUB_METRIC:" + json.dumps(payload, sort_keys=True), flush=True)


def test_metric_baseline(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    record = _run_workload(tmp_path, monkeypatch, fast=False)
    _emit(record)
    assert record["open_inspect_repository_calls"] == _WORKLOAD_STORES
    assert record["schema_template"] == {"hits": 0, "misses": 0, "builds": 0, "fallbacks": 0}


def test_metric_delta(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    record = _run_workload(tmp_path, monkeypatch, fast=True)
    _emit(record)
    assert record["open_inspect_repository_calls"] == 0
    stats = record["schema_template"]
    assert isinstance(stats, dict)
    assert stats["hits"] >= _WORKLOAD_STORES - 1, stats
    assert stats["fallbacks"] == 0, stats
