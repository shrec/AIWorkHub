"""NF-2026-03244 / NF-2026-03245: two storage costs of a Source Graph refresh.

* The recommendation self-check is a small sidecar beside the database, so a
  refresh that changed one file replaces the live database file exactly once.
* A bloated FTS5 index is merged in the private candidate, at most once a day,
  and an sqlite error while merging never costs the refresh its generation.

Every test builds its own repository under ``tmp_path`` (parallel-safe).
"""

from __future__ import annotations

import json
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest

from aiworkhub import source_graph as sg
from aiworkhub import source_graph_daemon
from aiworkhub import source_graph_ext3 as sgext3
from aiworkhub import worker_ai_tools_mcp
from aiworkhub.repository_state import bootstrap_repository

MODULES = 30
BLOAT_ROUNDS = 25
# The test index is small; lower the size floor so the ratio alone decides.
TEST_FLOOR_BYTES = 64 * 1024


@pytest.fixture(autouse=True)
def in_process_daemon_builds(monkeypatch):
    # The daemon builds in a subprocess by default; the spies below must see it.
    monkeypatch.setenv(
        source_graph_daemon.BUILD_EXECUTION_ENV, source_graph_daemon.BUILD_EXECUTION_THREAD
    )


@pytest.fixture(autouse=True)
def _stop_daemons():
    yield
    source_graph_daemon.stop_all_daemons()


def _write_module(root: Path, index: int, revision: int = 0) -> None:
    body = "".join(
        f"def symbol_{index}_{fn}(value):\n    return value + {fn} + {revision}\n\n"
        for fn in range(40)
    )
    (root / f"module_{index:03d}.py").write_text(body, encoding="utf-8")


def _repo(tmp_path: Path, modules: int = MODULES) -> Path:
    root = tmp_path / "repo"
    root.mkdir()
    bootstrap_repository(root, repo_name="repo")
    for index in range(modules):
        _write_module(root, index)
    return root


def _read(db: Path, sql: str) -> Any:
    with closing(sg.connect(db, read_only=True)) as conn:
        row = conn.execute(sql).fetchone()
    return row[0] if row else None


def _last_build(db: Path) -> dict[str, Any]:
    return json.loads(_read(db, "SELECT value FROM meta WHERE key='last_build'"))


def _fts_bytes(db: Path) -> int:
    return int(_read(db, "SELECT COALESCE(SUM(LENGTH(block)), 0) FROM entities_fts_data"))


def _bloat(db: Path) -> None:
    """Leave the FTS index the way repeated delete/reinsert without merging does."""

    with closing(sg.connect(db)) as conn:
        with conn:
            conn.execute("INSERT INTO entities_fts(entities_fts, rank) VALUES('automerge', 0)")
            conn.execute("INSERT INTO entities_fts(entities_fts, rank) VALUES('crisismerge', 1000)")
        for _ in range(BLOAT_ROUNDS):
            with conn:
                conn.execute("DELETE FROM entities_fts")
                conn.execute(
                    "INSERT INTO entities_fts(rowid, entity_id, name, qualname, signature, "
                    "file_path) SELECT id, id, name, qualname, signature, file_path FROM entities"
                )


def _sample(repo: Path) -> dict[str, list[str]]:
    return {
        symbol: sorted(m["qualname"] for m in sg.focus(repo, symbol, budget=8)["matches"])
        for symbol in ("symbol_3_7", "symbol_12_30", "symbol_29_0")
    }


def _stamp(db: Path) -> str | None:
    return _read(db, f"SELECT value FROM meta WHERE key='{sgext3.FTS_OPTIMIZED_META_KEY}'")


def _refresh(repo: Path, revision: int):
    _write_module(repo, 0, revision)
    return sg.build_index(repo)


# ---------------------------------------------------------------------------
# (1) one publication per refresh
# ---------------------------------------------------------------------------


def test_refresh_of_one_changed_file_replaces_the_database_exactly_once(tmp_path, monkeypatch):
    repo = _repo(tmp_path, modules=3)
    monkeypatch.setattr(
        worker_ai_tools_mcp, "source_graph_recommendation_roundtrip_gate",
        lambda _context: {"ok": True, "status": "ready"},
    )
    daemon = source_graph_daemon.SourceGraphDaemon(repo)
    assert daemon._run_one_build() is True
    canonical = sg.resolve_db_path(repo)
    calls = {"published": 0, "replaced": 0}
    real_publish, real_replace = sg._publish_staged_generation, sg.atomic_replace

    def publish(*args, **kwargs):
        calls["published"] += 1
        return real_publish(*args, **kwargs)

    def replace(source, destination):
        calls["replaced"] += int(Path(destination) == canonical)
        return real_replace(source, destination)

    monkeypatch.setattr(sg, "_publish_staged_generation", publish)
    monkeypatch.setattr(sg, "atomic_replace", replace)

    _write_module(repo, 0, revision=1)
    assert daemon._run_one_build() is True

    assert daemon._last_report["generation_reused"] is False
    assert calls == {"published": 1, "replaced": 1}
    health = source_graph_daemon.daemon_health(repo)
    assert health["recommendation_resolvability"]["current_generation"] is True
    assert health["recommendation_resolvability"]["ok"] is True
    assert health["recommendation_resolvability"]["finished_at"] == _last_build(canonical)["finished_at"]


def test_health_of_a_database_written_by_the_previous_version_shows_its_self_check(tmp_path):
    repo = _repo(tmp_path, modules=2)
    sg.build_index(repo)
    canonical = sg.resolve_db_path(repo)
    generation = _last_build(canonical)
    stored = {
        "ok": True, "status": "ready", "legacy": True,
        "finished_at": generation["finished_at"], "build_revision": generation["build_revision"],
    }
    with closing(sg.connect(canonical)) as conn:
        with conn:
            conn.execute(
                "INSERT INTO meta(key, value) VALUES('recommendation_roundtrip', ?)",
                (json.dumps(stored),),
            )
    assert not sgext3.roundtrip_path(canonical).exists()

    shown = source_graph_daemon.daemon_health(repo)["recommendation_resolvability"]

    assert shown["legacy"] is True and shown["ok"] is True
    assert shown["current_generation"] is True


def test_sidecar_of_another_generation_is_not_the_current_self_check(tmp_path):
    repo = _repo(tmp_path, modules=2)
    sg.build_index(repo)
    canonical = sg.resolve_db_path(repo)
    generation = _last_build(canonical)
    sg.record_recommendation_roundtrip(
        repo, {"ok": True, "finished_at": "2020-01-01T00:00:00+00:00",
               "build_revision": generation["build_revision"]},
    )

    shown = source_graph_daemon.daemon_health(repo)["recommendation_resolvability"]

    assert shown is None
    assert sgext3.resolve_roundtrip(canonical, generation, None) is None
    assert sgext3.resolve_roundtrip(canonical, None, '{"x": 1}') == {"x": 1}


def test_oversized_or_unserialisable_self_check_is_refused_without_touching_the_database(tmp_path):
    repo = _repo(tmp_path, modules=2)
    sg.build_index(repo)
    canonical = sg.resolve_db_path(repo)
    before = canonical.read_bytes()

    with pytest.raises(OSError):
        sg.record_recommendation_roundtrip(repo, {"blob": "x" * sgext3.MAX_ROUNDTRIP_BYTES})
    with pytest.raises(TypeError):
        sg.record_recommendation_roundtrip(repo, {"bad": object()})

    assert canonical.read_bytes() == before
    assert not sgext3.roundtrip_path(canonical).exists()
    assert not [p for p in canonical.parent.iterdir() if p.name.endswith(".tmp")]


# ---------------------------------------------------------------------------
# (2) optimize a bloated FTS index
# ---------------------------------------------------------------------------


def test_bloated_index_shrinks_after_one_refresh_with_the_same_matches(tmp_path, monkeypatch):
    monkeypatch.setattr(sgext3, "FTS_BLOAT_FLOOR_BYTES", TEST_FLOOR_BYTES)
    repo = _repo(tmp_path)
    sg.build_index(repo)
    canonical = sg.resolve_db_path(repo)
    _bloat(canonical)
    bloated_bytes, bloated_file = _fts_bytes(canonical), canonical.stat().st_size
    before = _sample(repo)
    assert all(before.values())

    report = _refresh(repo, 1)

    assert report.fts_optimized is True and report.fts_optimize_error == ""
    assert _fts_bytes(canonical) * 4 < bloated_bytes
    assert canonical.stat().st_size < bloated_file
    assert _sample(repo) == before
    assert _stamp(canonical)


def test_second_refresh_within_a_day_does_not_optimize_again(tmp_path, monkeypatch):
    monkeypatch.setattr(sgext3, "FTS_BLOAT_FLOOR_BYTES", TEST_FLOOR_BYTES)
    repo = _repo(tmp_path)
    sg.build_index(repo)
    canonical = sg.resolve_db_path(repo)
    _bloat(canonical)
    assert _refresh(repo, 1).fts_optimized is True
    stamp = _stamp(canonical)

    _bloat(canonical)
    bloated_bytes = _fts_bytes(canonical)
    again = _refresh(repo, 2)

    assert again.fts_optimized is False and again.fts_optimize_error == ""
    assert _stamp(canonical) == stamp
    assert _fts_bytes(canonical) >= bloated_bytes

    yesterday = (datetime.now(timezone.utc) - timedelta(days=2)).isoformat()
    with closing(sg.connect(canonical)) as conn:
        with conn:
            conn.execute(
                "UPDATE meta SET value=? WHERE key=?", (yesterday, sgext3.FTS_OPTIMIZED_META_KEY)
            )
    assert _refresh(repo, 3).fts_optimized is True
    assert _stamp(canonical) > yesterday


def test_index_that_is_not_bloated_is_not_optimized(tmp_path, monkeypatch):
    repo = _repo(tmp_path)
    sg.build_index(repo)
    canonical = sg.resolve_db_path(repo)

    # Under the production size floor nothing is ever worth a merge ...
    assert _refresh(repo, 1).fts_optimized is False
    # ... and above it a freshly built index is still far under the ratio.
    monkeypatch.setattr(sgext3, "FTS_BLOAT_FLOOR_BYTES", 0)
    report = _refresh(repo, 2)

    assert report.fts_optimized is False and report.fts_optimize_error == ""
    assert _stamp(canonical) is None


def test_sqlite_error_during_optimize_keeps_a_published_generation_and_names_the_error(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(sgext3, "FTS_BLOAT_FLOOR_BYTES", TEST_FLOOR_BYTES)
    repo = _repo(tmp_path)
    sg.build_index(repo)
    canonical = sg.resolve_db_path(repo)
    _bloat(canonical)
    with closing(sg.connect(canonical)) as conn:
        with conn:
            conn.execute(
                "CREATE TRIGGER nf03244_boom BEFORE INSERT ON meta "
                f"WHEN NEW.key='{sgext3.FTS_OPTIMIZED_META_KEY}' "
                "BEGIN SELECT RAISE(ABORT, 'optimize_boom'); END"
            )
    before = _sample(repo)

    report = _refresh(repo, 1)

    assert report.fts_optimized is False
    assert report.fts_optimize_error.startswith("fts_optimize_failed:")
    assert "optimize_boom" in report.fts_optimize_error
    assert _last_build(canonical)["finished_at"] == report.finished_at
    assert _stamp(canonical) is None
    assert _sample(repo) == before
    assert report.to_json()["fts_optimize_error"] == report.fts_optimize_error
