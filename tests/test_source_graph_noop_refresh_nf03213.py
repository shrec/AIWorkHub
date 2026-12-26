"""NF-2026-03213: a refresh that finds nothing changed writes no byte of the DB.

An idle repository used to stage, copy and publish its whole Source Graph
generation twice per refresh: once from ``build_index`` and once from the
daemon's ``record_recommendation_roundtrip``. These tests pin the new
contract: a no-op incremental refresh reads the live generation read-only,
enters no candidate, publishes nothing, leaves the live file's identity and
bytes unchanged and only refreshes the small ``.verified.json`` receipt --
while every real change, and every case that may not be reused, still builds
and publishes exactly as before.

Every test builds its own repository under ``tmp_path`` (parallel-safe).
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import shutil
import subprocess
import time
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Callable

import pytest

from aiworkhub import source_graph as sg
from aiworkhub import source_graph_daemon
from aiworkhub import source_graph_insights as sginsights
from aiworkhub import source_graph_partition as sgpartition
from aiworkhub import source_graph_verified as sgverified
from aiworkhub import source_graph_xlang as sgxlang
from aiworkhub import worker_ai_tools_mcp
from aiworkhub.repository_state import bootstrap_repository

RULES: list[dict[str, Any]] = [{"kind": "sql_in_json", "files": ["templates/*.json"]}]


@pytest.fixture(autouse=True)
def in_process_daemon_builds(monkeypatch):
    # The daemon builds in a subprocess by default; the spies below must see
    # the build, so keep it in-process exactly like the lifecycle tests do.
    monkeypatch.setenv(
        source_graph_daemon.BUILD_EXECUTION_ENV,
        source_graph_daemon.BUILD_EXECUTION_THREAD,
    )


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(text.encode("utf-8"))


def _repo(tmp_path: Path, name: str = "repo") -> Path:
    root = tmp_path / name
    root.mkdir()
    bootstrap_repository(root, repo_name=name)
    _write(root / "pkg" / "mod.py", "def alpha():\n    return 1\n")
    _write(
        root / "pkg" / "other.py",
        "from pkg.mod import alpha\n\n\ndef beta():\n    return alpha()\n",
    )
    return root


def _write_rules(repo: Path, rules: Any) -> None:
    path = sg.ignore_config_path(repo)
    payload: dict[str, Any] = {}
    if path.exists():
        payload = json.loads(path.read_text(encoding="utf-8"))
    revision = payload.get("revision")
    if payload.get("schema_id") != sg.POLICY_SCHEMA_ID or not isinstance(revision, int) or revision < 1:
        revision = 1
    payload.update(schema_id=sg.POLICY_SCHEMA_ID, revision=revision)
    if rules is None:
        payload.pop("cross_language_rules", None)
    else:
        payload["cross_language_rules"] = rules
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2), encoding="utf-8")


def _identity(db: Path) -> tuple[int, int, int, str]:
    observed = db.stat()
    return (
        observed.st_ino, observed.st_size, observed.st_mtime_ns,
        hashlib.sha256(db.read_bytes()).hexdigest(),
    )


def _spy(monkeypatch) -> dict[str, int]:
    calls = {"staged": 0, "published": 0}
    real_staged = sg._staged_generation
    real_publish = sg._publish_staged_generation

    @contextlib.contextmanager
    def staged(*args, **kwargs):
        calls["staged"] += 1
        with real_staged(*args, **kwargs) as path:
            yield path

    def publish(*args, **kwargs):
        calls["published"] += 1
        return real_publish(*args, **kwargs)

    monkeypatch.setattr(sg, "_staged_generation", staged)
    monkeypatch.setattr(sg, "_publish_staged_generation", publish)
    return calls


def _leftovers(db: Path) -> list[str]:
    return sorted(
        entry.name for entry in db.parent.iterdir()
        if sg.STAGING_NAME_MARK in entry.name
        or entry.name.endswith("-journal")
        or (entry.name.startswith(sgverified.verified_path(db).name) and entry.name.endswith(".tmp"))
    )


def _set_meta(db: Path, key: str, value: str | None) -> None:
    with closing(sg.connect(db)) as conn:
        if value is None:
            conn.execute("DELETE FROM meta WHERE key=?", (key,))
        else:
            conn.execute(
                "INSERT INTO meta(key, value) VALUES(?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (key, value),
            )
        conn.commit()


def _last_build(db: Path) -> dict[str, Any]:
    with closing(sg.connect(db, read_only=True)) as conn:
        row = conn.execute("SELECT value FROM meta WHERE key='last_build'").fetchone()
    return json.loads(row[0])


def _edit_last_build(db: Path, **changes: Any) -> None:
    payload = _last_build(db)
    payload.update(changes)
    _set_meta(db, "last_build", json.dumps(payload))


# ---------------------------------------------------------------------------
# The no-op refresh itself.
# ---------------------------------------------------------------------------


def test_second_build_with_nothing_changed_writes_no_byte(tmp_path, monkeypatch):
    repo = _repo(tmp_path)
    first = sg.build_index(repo)
    db = sg.resolve_db_path(repo)
    before = _identity(db)
    pin_identity = sgpartition._generation(db.stat())
    calls = _spy(monkeypatch)
    tails: list[str] = []
    for name in ("_lsp_enrich_after_publish", "_refresh_literal_index_after_publish"):
        real_tail = getattr(sg, name)

        def tail(*args, _name=name, _real=real_tail, **kwargs):
            tails.append(_name)
            return _real(*args, **kwargs)

        monkeypatch.setattr(sg, name, tail)
    probes: list[Path] = []
    real_probe = sg.probe_generation

    def probe(db_path, *args, **kwargs):
        probes.append(Path(db_path))
        return real_probe(db_path, *args, **kwargs)

    monkeypatch.setattr(sg, "probe_generation", probe)

    second = sg.build_index(repo)

    assert calls == {"staged": 0, "published": 0}
    # Enrichment and the literal index still follow a reused generation.
    assert tails == ["_lsp_enrich_after_publish", "_refresh_literal_index_after_publish"]
    # The live generation passed the publication probe before it was vouched for.
    assert probes == [db]
    assert _identity(db) == before
    # A partition pin identifies the generation by dev/ino/size/mtime_ns.
    assert sgpartition._generation(db.stat()) == pin_identity
    assert first.generation_reused is False
    assert second.generation_reused is True
    assert second.to_json()["generation_reused"] is True
    assert second.finished_at == first.finished_at
    assert second.index_quality == first.index_quality
    assert second.quality_reused is True
    assert second.files_changed == 0 and second.files_removed == 0
    assert second.db_path == str(db)
    assert second.phase_seconds["total"] >= 0.0
    assert _leftovers(db) == []

    receipt = sgverified.verified_path(db)
    assert receipt.is_file()
    assert not receipt.name.startswith(sg._staging_prefix(db))
    record = sgverified.read_verified(db, _last_build(db))
    assert record is not None
    assert record["finished_at"] == first.finished_at
    assert record["build_revision"] == sg.BUILD_REVISION

    # The receipt is never itself a change: the next refresh is reused too,
    # and the receipt survives the staging cleanup every build runs.
    third = sg.build_index(repo)
    assert third.generation_reused is True
    assert calls == {"staged": 0, "published": 0}
    assert _identity(db) == before
    assert receipt.is_file()
    assert _leftovers(db) == []


def test_real_change_after_reuse_publishes_a_new_generation(tmp_path, monkeypatch):
    repo = _repo(tmp_path)
    first = sg.build_index(repo)
    assert sg.build_index(repo).generation_reused is True
    db = sg.resolve_db_path(repo)
    calls = _spy(monkeypatch)

    _write(repo / "pkg" / "mod.py", "def alpha():\n    return 2\n\n\ndef gamma():\n    return 3\n")
    changed = sg.build_index(repo)

    assert calls == {"staged": 1, "published": 1}
    assert changed.generation_reused is False
    assert changed.files_changed == 1
    assert changed.finished_at != first.finished_at
    assert _last_build(db)["finished_at"] == changed.finished_at
    # The old receipt names another generation now: it vouches for nothing.
    assert sgverified.read_verified(db, _last_build(db)) is None
    assert _leftovers(db) == []


# ---------------------------------------------------------------------------
# Every case that has something to write, or may not be reused, publishes.
# ---------------------------------------------------------------------------


def _content_change(repo: Path, db: Path) -> None:
    _write(repo / "pkg" / "mod.py", "def alpha():\n    return 42\n")


def _removed_file(repo: Path, db: Path) -> None:
    (repo / "pkg" / "other.py").unlink()


def _new_file(repo: Path, db: Path) -> None:
    _write(repo / "pkg" / "fresh.py", "def fresh():\n    return 0\n")


def _marked_corrupt(repo: Path, db: Path) -> None:
    sg.record_generation_corrupt(db, operation="nf03213_test", findings=["forced"])


def _other_build_revision(repo: Path, db: Path) -> None:
    _edit_last_build(db, build_revision="aiworkhub.source_graph.semantic.v0")


def _failed_status(repo: Path, db: Path) -> None:
    _edit_last_build(db, status="failed", files_skipped=1)


def _files_skipped(repo: Path, db: Path) -> None:
    _edit_last_build(db, files_skipped=1)


def _single_file_metadata(repo: Path, db: Path) -> None:
    _set_meta(db, "single_file_generation_metadata", "true")


@pytest.mark.parametrize(
    "mutate",
    [
        _content_change, _removed_file, _new_file, _marked_corrupt,
        _other_build_revision, _failed_status, _files_skipped, _single_file_metadata,
    ],
    ids=lambda mutate: mutate.__name__.lstrip("_"),
)
def test_change_or_unreusable_generation_still_publishes(
    tmp_path, monkeypatch, mutate: Callable[[Path, Path], None],
):
    repo = _repo(tmp_path)
    sg.build_index(repo)
    db = sg.resolve_db_path(repo)
    mutate(repo, db)
    before = _identity(db)
    calls = _spy(monkeypatch)

    report = sg.build_index(repo)

    assert calls["staged"] == 1 and calls["published"] == 1
    assert report.generation_reused is False
    assert _identity(db) != before
    assert _last_build(db)["finished_at"] == report.finished_at
    assert _last_build(db).get("status") != "failed"
    assert _leftovers(db) == []
    # Once the published generation is clean again, idle refreshes reuse it.
    assert sg.build_index(repo).generation_reused is True
    assert calls["published"] == 1


def test_mtime_only_touch_publishes_once_then_reuses(tmp_path, monkeypatch):
    repo = _repo(tmp_path)
    sg.build_index(repo)
    db = sg.resolve_db_path(repo)
    target = repo / "pkg" / "mod.py"
    prior_mtime = target.stat().st_mtime_ns
    # Same bytes rewritten: only the stat hint moves (no os.utime needed).
    deadline = time.monotonic() + 5
    while target.stat().st_mtime_ns == prior_mtime and time.monotonic() < deadline:
        time.sleep(0.01)
        target.write_bytes(target.read_bytes())
    assert target.stat().st_mtime_ns != prior_mtime
    calls = _spy(monkeypatch)

    touched = sg.build_index(repo)
    assert touched.generation_reused is False
    assert touched.files_changed == 0
    assert calls == {"staged": 1, "published": 1}

    again = sg.build_index(repo)
    assert again.generation_reused is True
    assert again.finished_at == touched.finished_at
    assert calls == {"staged": 1, "published": 1}


@pytest.mark.parametrize(
    "initial, changed",
    [
        (None, RULES),
        (RULES, RULES + [{"kind": "sql_in_json", "files": ["queries/*.json"]}]),
        (RULES, None),
    ],
    ids=["added", "edited", "removed"],
)
def test_cross_language_rule_config_change_publishes(tmp_path, monkeypatch, initial, changed):
    repo = _repo(tmp_path)
    if initial is not None:
        _write_rules(repo, initial)
    sg.build_index(repo)
    assert sg.build_index(repo).generation_reused is True
    db = sg.resolve_db_path(repo)
    _write_rules(repo, changed)
    calls = _spy(monkeypatch)

    report = sg.build_index(repo)

    assert report.generation_reused is False
    assert calls == {"staged": 1, "published": 1}
    with closing(sg.connect(db, read_only=True)) as conn:
        state = sgxlang._load_state(conn)
    if changed is None:
        assert state is None
    else:
        assert state and state["digest"] == sgxlang.rules_digest(
            sg.load_ignore_policy(repo).cross_language_rules
        )
    assert sg.build_index(repo).generation_reused is True
    assert calls["published"] == 1


def test_full_and_explicit_db_path_builds_are_unchanged(tmp_path, monkeypatch):
    repo = _repo(tmp_path)
    sg.build_index(repo)
    db = sg.resolve_db_path(repo)
    calls = _spy(monkeypatch)

    full = sg.build_index(repo, incremental=False)
    assert full.generation_reused is False
    assert calls == {"staged": 1, "published": 1}
    assert _last_build(db)["finished_at"] == full.finished_at

    private = tmp_path / "private" / "graph.sqlite3"
    private.parent.mkdir()
    first_private = sg.build_index(repo, db_path=private)
    second_private = sg.build_index(repo, db_path=private)
    assert first_private.generation_reused is False
    assert second_private.generation_reused is False
    assert second_private.finished_at != first_private.finished_at
    assert _last_build(private)["finished_at"] == second_private.finished_at
    assert not sgverified.verified_path(private).exists()
    assert calls == {"staged": 1, "published": 1}


def _git(repo: Path, *args: str) -> None:
    subprocess.run(
        [
            "git", "-c", "user.name=nf03213", "-c", "user.email=nf03213@example.invalid",
            "-c", "commit.gpgsign=false", *args,
        ],
        cwd=repo, check=True, capture_output=True, timeout=60,
    )


@pytest.mark.skipif(shutil.which("git") is None, reason="git executable not available")
def test_moved_git_head_publishes_only_when_the_walk_is_due(tmp_path, monkeypatch):
    repo = _repo(tmp_path)
    _git(repo, "init", "-q")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "one")
    sg.build_index(repo)
    assert sg.build_index(repo).generation_reused is True
    db = sg.resolve_db_path(repo)
    _git(repo, "commit", "-q", "--allow-empty", "-m", "two")
    calls = _spy(monkeypatch)

    # Inside the retry window the moved HEAD walks nothing and writes nothing.
    assert sg.build_index(repo).generation_reused is True
    assert calls == {"staged": 0, "published": 0}

    monkeypatch.setattr(sginsights, "GIT_WALK_RETRY_SECONDS", 0)
    walked = sg.build_index(repo)
    assert walked.generation_reused is False
    assert calls == {"staged": 1, "published": 1}
    with closing(sg.connect(db, read_only=True)) as conn:
        head = conn.execute("SELECT value FROM meta WHERE key='git_history_head'").fetchone()
    expected = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=repo, check=True, capture_output=True,
        text=True, timeout=60,
    ).stdout.strip()
    assert head is not None and head[0] == expected


# ---------------------------------------------------------------------------
# The read-only rule predicate agrees with resolve_rule_edges.
# ---------------------------------------------------------------------------


def test_rule_pass_needed_agrees_with_resolve_rule_edges(tmp_path):
    repo = _repo(tmp_path)
    _write(repo / "templates" / "q.json", json.dumps({"Query": ["SELECT 1 FROM t"]}) + "\n")
    _write_rules(repo, RULES)
    rules = sg.load_ignore_policy(repo).cross_language_rules
    _write_rules(repo, RULES + [{"kind": "sql_in_json", "files": ["queries/*.json"]}])
    other_rules = sg.load_ignore_policy(repo).cross_language_rules
    assert rules and other_rules and rules != other_rules
    conn = sg.connect(tmp_path / "predicate.sqlite3")

    def resolve(active) -> str:
        return sgxlang.resolve_configured_rule_edges(
            conn, repo, active, changed_paths=set(),
            deny_read_globs=lambda _root: (),
            read_denied=lambda _root, _rel, _globs: False,
            bootstrap_busy=lambda: False,
        )["mode"]

    def agrees(active, *, commit: bool = False) -> bool:
        predicted = sgxlang.rule_pass_needed(conn, active)
        mode = resolve(active)
        if commit:
            conn.commit()
        else:
            conn.rollback()
        assert predicted == (mode not in {"unconfigured", "unchanged"}), mode
        return predicted

    try:
        assert agrees(()) is False  # unconfigured
        assert agrees(rules, commit=True) is True  # full: no state yet
        assert agrees(rules) is False  # unchanged
        assert agrees(other_rules) is True  # digest differs
        assert agrees(()) is True  # cleared
        state = sgxlang._load_state(conn)
        assert state
        state["retry_files"] = ["templates/q.json"]
        conn.execute(
            "UPDATE meta SET value=? WHERE key=?",
            (json.dumps(state), sgxlang.STATE_META_KEY),
        )
        conn.commit()
        assert agrees(rules) is True  # a file the last pass could not read
        conn.execute(
            "UPDATE meta SET value='not json' WHERE key=?", (sgxlang.STATE_META_KEY,),
        )
        conn.commit()
        assert agrees(rules) is True  # unreadable state forces a full pass
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# The verified receipt: readers, refresh completion and health age.
# ---------------------------------------------------------------------------


def test_refresh_requested_after_finished_at_is_satisfied_by_a_reused_build(tmp_path):
    repo = _repo(tmp_path)
    first = sg.build_index(repo)
    time.sleep(0.02)
    requested = datetime.now(timezone.utc).isoformat()
    assert source_graph_daemon._generation_finished_after(repo, requested) == ""
    time.sleep(0.02)

    second = sg.build_index(repo)

    assert second.generation_reused is True
    # Another reader sees the refresh completed, and same-generation identity
    # still compares the unchanged finished_at.
    assert source_graph_daemon._generation_finished_after(repo, requested) == first.finished_at
    later = (datetime.now(timezone.utc) + timedelta(seconds=5)).isoformat()
    assert source_graph_daemon._generation_finished_after(repo, later) == ""


def test_health_age_counts_from_verified_at_and_ignores_foreign_receipts(tmp_path):
    repo = _repo(tmp_path)
    sg.build_index(repo)
    db = sg.resolve_db_path(repo)
    old = "2020-01-01T00:00:00+00:00"
    _edit_last_build(db, finished_at=old)
    receipt = sgverified.verified_path(db)

    def health() -> dict[str, Any]:
        out = source_graph_daemon.daemon_health(repo)
        assert out["generation_read_error"] == ""
        return out

    missing = health()
    assert missing["last_success_at"] == old
    assert missing["index_age_seconds"] > 86400 * 365

    verified_at = datetime.now(timezone.utc).isoformat()
    sgverified.record_verified(
        db, SimpleNamespace(finished_at=old, build_revision=sg.BUILD_REVISION),
        verified_at=verified_at,
    )
    rows = source_graph_daemon._read_canonical_meta_readonly(repo, db)
    assert rows["verified_at"] == verified_at
    fresh = health()
    assert fresh["last_success_at"] == verified_at
    assert 0 <= fresh["index_age_seconds"] < 600

    sgverified.record_verified(
        db, SimpleNamespace(finished_at="2019-01-01T00:00:00+00:00", build_revision=sg.BUILD_REVISION),
        verified_at=verified_at,
    )
    assert "verified_at" not in source_graph_daemon._read_canonical_meta_readonly(repo, db)
    assert health()["index_age_seconds"] > 86400 * 365

    sgverified.record_verified(
        db, SimpleNamespace(finished_at=old, build_revision="another.revision"),
        verified_at=verified_at,
    )
    assert health()["index_age_seconds"] > 86400 * 365

    receipt.write_text("{not json", encoding="utf-8")
    assert sgverified.read_verified(db, _last_build(db)) is None
    assert health()["index_age_seconds"] > 86400 * 365

    receipt.write_bytes(b"{" + b" " * (sgverified.MAX_RECORD_BYTES + 8) + b"}")
    assert sgverified.read_verified(db, _last_build(db)) is None

    receipt.unlink()
    assert sgverified.read_verified(db, _last_build(db)) is None
    assert health()["index_age_seconds"] > 86400 * 365


# ---------------------------------------------------------------------------
# Daemon: no recommendation republish for a reused generation.
# ---------------------------------------------------------------------------


def _daemon_spies(monkeypatch, verdict: dict[str, Any]) -> dict[str, int]:
    counts = {"gate": 0, "record": 0}
    real_record = sg.record_recommendation_roundtrip

    def gate(_context):
        counts["gate"] += 1
        return dict(verdict)

    def record(*args, **kwargs):
        counts["record"] += 1
        return real_record(*args, **kwargs)

    monkeypatch.setattr(worker_ai_tools_mcp, "source_graph_recommendation_roundtrip_gate", gate)
    monkeypatch.setattr(sg, "record_recommendation_roundtrip", record)
    return counts


def test_idle_daemon_cycles_neither_probe_nor_republish(tmp_path, monkeypatch):
    repo = _repo(tmp_path)
    counts = _daemon_spies(monkeypatch, {"ok": True, "status": "ready"})
    daemon = source_graph_daemon.SourceGraphDaemon(repo)
    assert daemon._run_one_build() is True
    assert counts == {"gate": 1, "record": 1}
    db = sg.resolve_db_path(repo)
    before = _identity(db)

    assert daemon._run_one_build() is True
    assert daemon._run_one_build() is True

    assert counts == {"gate": 1, "record": 1}
    assert _identity(db) == before
    assert daemon._status == source_graph_daemon.STATUS_READY
    report = daemon._last_report
    assert report["generation_reused"] is True
    assert report["recommendation_resolvability"]["ok"] is True
    assert report["recommendation_resolvability"]["reused_from_previous_generation"] is True
    health = source_graph_daemon.daemon_health(repo)
    assert health["recommendation_resolvability"]["current_generation"] is True
    assert health["recommendation_resolvability"]["ok"] is True

    # A fresh daemon (process restart) takes the persisted verdict.
    restarted = source_graph_daemon.SourceGraphDaemon(repo)
    assert restarted._run_one_build() is True
    assert counts == {"gate": 1, "record": 1}
    assert _identity(db) == before
    assert restarted._last_report["recommendation_resolvability"]["ok"] is True

    # A real change publishes and probes exactly as before.
    _write(repo / "pkg" / "mod.py", "def alpha():\n    return 7\n")
    assert restarted._run_one_build() is True
    assert restarted._last_report["generation_reused"] is False
    assert counts == {"gate": 2, "record": 2}
    assert _identity(db) != before


def test_stored_verdict_that_is_not_ok_is_probed_again(tmp_path, monkeypatch):
    repo = _repo(tmp_path)
    counts = _daemon_spies(monkeypatch, {"ok": False, "status": "degraded"})
    assert source_graph_daemon.SourceGraphDaemon(repo)._run_one_build() is True
    assert counts == {"gate": 1, "record": 1}

    counts = _daemon_spies(monkeypatch, {"ok": True, "status": "ready"})
    restarted = source_graph_daemon.SourceGraphDaemon(repo)
    assert restarted._run_one_build() is True

    assert restarted._last_report["generation_reused"] is True
    assert counts == {"gate": 1, "record": 1}
    assert restarted._last_report["recommendation_resolvability"]["ok"] is True


def test_stored_verdict_of_another_generation_is_probed_again(tmp_path, monkeypatch):
    repo = _repo(tmp_path)
    sg.build_index(repo)
    sg.record_recommendation_roundtrip(
        repo,
        {
            "ok": True, "status": "ready",
            "finished_at": "2020-01-01T00:00:00+00:00",
            "build_revision": sg.BUILD_REVISION,
        },
    )
    counts = _daemon_spies(monkeypatch, {"ok": True, "status": "ready"})
    daemon = source_graph_daemon.SourceGraphDaemon(repo)

    assert daemon._run_one_build() is True

    assert daemon._last_report["generation_reused"] is True
    assert counts == {"gate": 1, "record": 1}
    verdict = daemon._last_report["recommendation_resolvability"]
    assert verdict["finished_at"] == daemon._last_report["finished_at"]
    assert verdict["reused_from_previous_generation"] is False


def test_verified_module_never_imports_source_graph():
    source = Path(sgverified.__file__).read_text(encoding="utf-8")
    assert "import source_graph\n" not in source
    assert "from . import source_graph " not in source
    assert "sqlite3.connect(" not in source
    assert os.path.basename(sgverified.__file__) == "source_graph_verified.py"
