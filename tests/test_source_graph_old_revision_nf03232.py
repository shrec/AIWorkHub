"""An index an earlier version wrote, met after an upgrade (NF-2026-03232).

Every search was refused with a message naming only the revision found, while
health and doctor both answered ok; an older version still open in another
window kept the writer and rebuilt its own index for as long as it ran.
"""

from __future__ import annotations

import json
import os
import sqlite3
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

_SRC = Path(__file__).resolve().parents[1] / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from aiworkhub import (  # noqa: E402
    doctor,
    source_graph,
    source_graph_daemon,
    source_graph_partition,
    source_graph_writer,
    task_store,
    worker_ai_tools_mcp,
)

OWN = source_graph.BUILD_REVISION
SERIES, _, _NUMBER = OWN.rpartition(".v")
OLDER, NEWER = (f"{SERIES}.v{int(_NUMBER) + step}" for step in (-1, 1))


@pytest.fixture
def repo(tmp_path, monkeypatch):
    monkeypatch.setenv(
        source_graph_daemon.BUILD_EXECUTION_ENV, source_graph_daemon.BUILD_EXECUTION_THREAD
    )
    root = tmp_path / "repo"
    root.mkdir()
    assert task_store.initialize_repository(root)["ok"]
    (root / "a.py").write_text("def a():\n    return 1\n", encoding="utf-8")
    monkeypatch.setattr(source_graph, "BUILD_REVISION", OLDER)
    source_graph.build_index(root, incremental=False)
    monkeypatch.setattr(source_graph, "BUILD_REVISION", OWN)
    return root


def _record_revision(root: Path, revision: str) -> None:
    conn = sqlite3.connect(source_graph.resolve_db_path(root))
    with conn:
        row = conn.execute("SELECT value FROM meta WHERE key='last_build'").fetchone()
        payload = {**json.loads(row[0]), "build_revision": revision}
        conn.execute("UPDATE meta SET value=? WHERE key='last_build'", (json.dumps(payload),))
    conn.close()


def _drop_one_index(root: Path) -> None:
    conn = sqlite3.connect(source_graph.resolve_db_path(root))
    with conn:
        name = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='index' AND sql IS NOT NULL"
        ).fetchone()[0]
        conn.execute(f"DROP INDEX {name}")
    conn.close()


def _bind(root: Path):
    return worker_ai_tools_mcp._canonical_source_graph_binding_for_repo(root)


def test_an_earlier_index_answers_while_its_rebuild_is_asked_for_once(repo, monkeypatch):
    asked: list[Path] = []
    daemon = SimpleNamespace(
        _stop_event=SimpleNamespace(is_set=lambda: False),
        is_running=lambda: True,
        request_refresh=lambda: asked.append(repo),
    )
    monkeypatch.setattr(source_graph_daemon, "get_daemon", lambda _root: daemon)
    monkeypatch.setattr(source_graph_daemon, "STALE_READ_NUDGE_COALESCE_SECONDS", 0.0)

    for _ in range(3):
        assert _bind(repo).db_path == source_graph.resolve_db_path(repo)
    assert asked == [repo]

    source_graph.build_index(repo, incremental=True)
    _bind(repo)
    assert asked == [repo], "a current index asks for nothing"


@pytest.mark.parametrize("case", ["another_series", "incomplete_schema"])
def test_an_index_that_cannot_answer_is_refused_with_the_way_out(repo, case):
    if case == "another_series":
        recorded = "aiworkhub.source_graph.other.v99"
        _record_revision(repo, recorded)
    else:
        recorded = OLDER
        _drop_one_index(repo)

    with pytest.raises(worker_ai_tools_mcp.WorkerToolError) as refused:
        _bind(repo)

    text = str(refused.value)
    assert text == (
        f"authority_source_graph_db_wrong_revision:{recorded} needs {OWN}; "
        "call aiworkhub_source_graph_refresh_now"
    )
    assert len(text) <= 160, "a longer reason loses the way out where replies cut it"


def test_a_review_overlay_builds_on_an_earlier_index_too(repo):
    db = source_graph.resolve_db_path(repo)
    source_graph_partition._verify_pinned_generation(db)
    _drop_one_index(repo)
    with pytest.raises(source_graph_partition.PartitionBasePinError, match="wrong_revision"):
        source_graph_partition._verify_pinned_generation(db)


def test_health_and_doctor_name_the_earlier_index_and_its_repair(repo):
    def probe() -> dict:
        health = source_graph_daemon.daemon_health(repo)
        return doctor.diagnose({"aiworkhub_source_graph_health": lambda: health})["probes"][0]

    entry = probe()
    assert entry["state"] == doctor.STATE_PROBLEM
    assert entry["summary"].startswith("source_graph_old_revision")
    assert OLDER in entry["summary"] and OWN in entry["summary"]
    assert "aiworkhub_source_graph_refresh_now" in json.dumps(entry)

    source_graph.build_index(repo, incremental=True)
    assert probe()["state"] == doctor.STATE_OK


def test_health_names_the_process_that_keeps_the_earlier_index():
    held = {"owner": False, "holder": {"pid": 4242}}
    problem = source_graph_daemon._revision_problem
    assert "writer pid 4242" in problem({"build_revision": OLDER, "writer_owner": held})
    assert "pid" not in problem({"build_revision": OLDER, "writer_owner": {"owner": True}})
    assert "pid" not in problem({"build_revision": OLDER})
    assert problem({"build_revision": OWN, "writer_owner": held}) == ""


@pytest.mark.parametrize(
    ("revision", "alive", "hands_over"),
    [(NEWER, True, True), (NEWER, False, False), (OWN, True, False), ("", True, False)],
)
def test_the_writer_goes_to_a_waiting_later_version(repo, monkeypatch, revision, alive, hands_over):
    daemon = source_graph_daemon.SourceGraphDaemon(repo)
    monkeypatch.setattr(daemon, "is_running", lambda: True)  # a live loop keeps the writer
    try:
        assert daemon._claim_writer()["owner"] is True
        source_graph_writer.submit_request(repo, build_revision=revision)
        if not alive:
            monkeypatch.setattr(
                source_graph_writer, "identity_liveness", lambda _identity: "dead"
            )

        assert daemon._run_one_build() is True

        waiting = source_graph_writer.pending_requests(repo)
        if hands_over:
            assert daemon.health()["status"] == source_graph_daemon.STATUS_STANDBY
            assert source_graph_writer.describe_owner(repo)["pid"] is None
            assert [row["build_revision"] for row in waiting] == [NEWER]
        else:
            assert daemon.health()["status"] == source_graph_daemon.STATUS_READY
            assert source_graph_writer.describe_owner(repo)["pid"] == os.getpid()
            assert waiting == []
    finally:
        daemon._release_writer()
