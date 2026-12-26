"""NF-2026-03199: an index refresh must not repeat repository-wide work.

A. a failed or timed-out git walk keeps the last good rows and head and is not
   repeated for six hours; a timeout ends the whole git process tree.
B. an incremental build reuses a fresh scorecard while at most 1 % of the files
   changed since it was measured.
C. the stale-read nudge window follows the last build's duration.
"""

from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

import pytest

from aiworkhub import platform_io
from aiworkhub import source_graph as sg
from aiworkhub import source_graph_daemon
from aiworkhub import source_graph_insights as sginsights
from aiworkhub.repository_state import bootstrap_repository

HOUR = 3600.0
T0 = 1_000_000.0


# ---------------------------------------------------------------------------
# A. git walk
# ---------------------------------------------------------------------------


def _make_conn() -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.execute("CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT)")
    conn.execute(
        "CREATE TABLE file_history (file_path TEXT PRIMARY KEY, "
        "commit_touches_90d INTEGER, lines_added_90d INTEGER, "
        "lines_deleted_90d INTEGER, authors_90d INTEGER, "
        "primary_author_90d TEXT, evidence TEXT)"
    )
    return conn


class _Git:
    """Scriptable git: rev-parse via ``subprocess.run``, the walk via its seam."""

    def __init__(self, monkeypatch, tmp_path: Path) -> None:
        self.head = "h1"
        self.walk_error: BaseException | None = None
        self.walk_rc = 0
        self.walks: list[tuple[list[str], float]] = []
        self.repo = tmp_path / "repo"
        (self.repo / ".git").mkdir(parents=True)
        monkeypatch.setattr(sginsights.subprocess, "run", self._rev_parse)
        monkeypatch.setattr(sginsights, "_run_git_walk", self._walk)

    def _rev_parse(self, argv, **_kwargs):
        return subprocess.CompletedProcess(argv, 0, stdout=self.head + "\n", stderr="")

    def _walk(self, argv, cwd, timeout):
        self.walks.append((list(argv), timeout))
        if self.walk_error is not None:
            raise self.walk_error
        return subprocess.CompletedProcess(
            argv, self.walk_rc, stdout="@@alice\n\n3\t1\tsrc/a.py\n", stderr="",
        )

    def refresh(self, conn: sqlite3.Connection, now: float) -> dict:
        plan = sginsights.compute_git_metrics(conn, self.repo, ["src/a.py"], now=now)
        sginsights.persist_git_metrics(conn, plan)
        conn.commit()
        return plan


def _meta(conn: sqlite3.Connection, key: str) -> str | None:
    row = conn.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
    return None if row is None else row["value"]


def _rows(conn: sqlite3.Connection) -> int:
    return int(conn.execute("SELECT COUNT(*) FROM file_history").fetchone()[0])


def test_failed_walk_keeps_rows_and_head_and_is_not_repeated(tmp_path, monkeypatch):
    git = _Git(monkeypatch, tmp_path)
    conn = _make_conn()
    first = git.refresh(conn, T0)
    assert first["action"] == "write"
    assert (_rows(conn), _meta(conn, "git_history_head")) == (1, "h1")
    assert git.walks[0][1] == sginsights.GIT_WALK_TIMEOUT_SECONDS == 60.0
    assert "--no-renames" in git.walks[0][0]

    git.head = "h2"
    git.walk_error = subprocess.TimeoutExpired("git", 60)
    failed_at = T0 + 7 * HOUR
    plan = git.refresh(conn, failed_at)
    assert plan["action"] == "kept"
    assert plan["result"]["available"] is False
    assert plan["result"]["reason"] == "TimeoutExpired"
    assert (_rows(conn), _meta(conn, "git_history_head")) == (1, "h1")
    attempt = json.loads(_meta(conn, "git_history_attempt"))
    assert attempt == {"head": "h2", "at": failed_at, "ok": False}
    assert len(git.walks) == 2

    # Same head within six hours: no git log, and the attempt clock is not reset.
    for offset in (60.0, 6 * HOUR - 1):
        kept = git.refresh(conn, failed_at + offset)
        assert kept["action"] == "kept"
        assert kept["result"]["reason"] == "git_walk_throttled"
    assert len(git.walks) == 2
    assert json.loads(_meta(conn, "git_history_attempt")) == attempt
    assert (_rows(conn), _meta(conn, "git_history_head")) == (1, "h1")

    git.walk_error = None
    git.refresh(conn, failed_at + 6 * HOUR + 1)
    assert len(git.walks) == 3
    assert _meta(conn, "git_history_head") == "h2"


def test_nonzero_exit_keeps_rows_and_head(tmp_path, monkeypatch):
    git = _Git(monkeypatch, tmp_path)
    conn = _make_conn()
    git.refresh(conn, T0)
    git.head = "h2"
    git.walk_rc = 128
    plan = git.refresh(conn, T0 + 7 * HOUR)
    assert plan["action"] == "kept"
    assert plan["result"] == {
        "available": False, "window": "90d", "reason": "git_exit_128", "files": [],
    }
    assert (_rows(conn), _meta(conn, "git_history_head")) == (1, "h1")


def test_moved_head_walks_only_after_six_hours(tmp_path, monkeypatch):
    git = _Git(monkeypatch, tmp_path)
    conn = _make_conn()
    git.refresh(conn, T0)
    git.head = "h2"
    git.refresh(conn, T0 + HOUR)
    git.refresh(conn, T0 + 6 * HOUR - 1)
    assert len(git.walks) == 1
    git.refresh(conn, T0 + 6 * HOUR + 1)
    assert len(git.walks) == 2
    assert _meta(conn, "git_history_head") == "h2"


def test_unknown_attempt_with_moved_head_walks(tmp_path, monkeypatch):
    git = _Git(monkeypatch, tmp_path)
    conn = _make_conn()
    git.refresh(conn, T0)
    conn.execute("UPDATE meta SET value='not json' WHERE key='git_history_attempt'")
    git.head = "h2"
    git.refresh(conn, T0 + 60)
    assert len(git.walks) == 2


def test_empty_table_walks_at_once_unless_a_failed_attempt_is_recent(tmp_path, monkeypatch):
    git = _Git(monkeypatch, tmp_path)
    conn = _make_conn()
    git.walk_rc = 128
    git.refresh(conn, T0)  # empty table, no attempt: walks at once (and fails)
    assert len(git.walks) == 1 and _rows(conn) == 0
    git.walk_rc = 0
    git.refresh(conn, T0 + 60)
    git.refresh(conn, T0 + 6 * HOUR - 1)
    assert len(git.walks) == 1 and _rows(conn) == 0
    git.refresh(conn, T0 + 6 * HOUR + 1)
    assert len(git.walks) == 2 and _rows(conn) == 1


def _alive(pid: int) -> bool:
    if platform_io.is_windows():
        return bool(platform_io.windows_pid_is_alive(pid))
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


@pytest.mark.wall_clock_bound
def test_timed_out_walk_ends_the_whole_process_tree_promptly(tmp_path):
    import conftest

    scale = conftest.wall_clock_scale()
    pid_file = tmp_path / "pids.txt"
    code = (
        "import os, subprocess, sys, time\n"
        "g = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(120)'])\n"
        "open(sys.argv[1], 'w').write('%d %d' % (os.getpid(), g.pid))\n"
        "time.sleep(120)\n"
    )
    timeout = 5.0 * scale
    started = time.monotonic()
    with pytest.raises(subprocess.TimeoutExpired):
        sginsights._run_git_walk([sys.executable, "-c", code, str(pid_file)], tmp_path, timeout)
    elapsed = time.monotonic() - started
    assert elapsed < timeout + 10.0 * scale, f"walk returned {elapsed:.1f}s after start"

    pids = [int(part) for part in pid_file.read_text().split()]
    assert len(pids) == 2
    deadline = time.monotonic() + 5.0 * scale
    while any(_alive(pid) for pid in pids) and time.monotonic() < deadline:
        time.sleep(0.05)
    assert [pid for pid in pids if _alive(pid)] == []


def test_walk_returns_output_of_a_finished_process(tmp_path):
    done = sginsights._run_git_walk(
        [sys.executable, "-c", "print('@@x')"], tmp_path, 30.0,
    )
    assert done.returncode == 0 and done.stdout.strip() == "@@x"


# ---------------------------------------------------------------------------
# B. quality scorecard reuse
# ---------------------------------------------------------------------------


def _scorecard(**extra) -> dict:
    card = {
        "build_revision": "rev", "finished_at": "2026-01-01T00:00:00+00:00",
        "measured_at": "2026-01-01T00:00:00+00:00", "changed_since_measured": 0,
    }
    card.update(extra)
    return card


def _reuse(previous, **kwargs):
    args = {
        "incremental": True, "changed": 1, "removed": 0, "files_seen": 1000,
        "finished_at": "2026-01-01T00:30:00+00:00", "build_revision": "rev",
    }
    args.update(kwargs)
    return sginsights.reusable_quality_scorecard(previous, **args)


def test_reuse_keeps_measured_at_and_accumulates_the_count():
    reused = _reuse(_scorecard(changed_since_measured=4), changed=3, removed=2)
    assert reused is not None
    assert reused["measured_at"] == "2026-01-01T00:00:00+00:00"
    assert reused["finished_at"] == "2026-01-01T00:30:00+00:00"
    assert reused["changed_since_measured"] == 9


@pytest.mark.parametrize(
    "previous, kwargs",
    [
        (None, {}),
        ({}, {}),
        (_scorecard(), {"incremental": False}),
        (_scorecard(), {"changed": 11}),  # 11 of 1000 files is over 1 %
        (_scorecard(changed_since_measured=10), {"changed": 1}),  # cumulative
        (_scorecard(), {"finished_at": "2026-01-01T01:00:00+00:00"}),  # 1 h old
        (_scorecard(), {"build_revision": "other"}),
        (_scorecard(measured_at="garbage"), {}),
        (_scorecard(measured_at=None), {}),
        (_scorecard(), {"finished_at": "garbage"}),
        (_scorecard(changed_since_measured="x"), {}),
        (_scorecard(), {"files_seen": 0}),
        (_scorecard(), {"finished_at": "2025-12-31T23:00:00+00:00"}),  # clock moved back
    ],
)
def test_reuse_refuses_and_measures(previous, kwargs):
    assert _reuse(previous, **kwargs) is None


def test_reuse_boundary_is_inclusive_at_one_percent():
    assert _reuse(_scorecard(), changed=10) is not None
    assert _reuse(_scorecard(), changed=11) is None


def test_noop_generation_reuses_regardless_of_age():
    old = _scorecard(measured_at="2020-01-01T00:00:00+00:00")
    reused = _reuse(old, changed=0, removed=0)
    assert reused is not None and reused["measured_at"] == old["measured_at"]
    assert _reuse(old, changed=0, removed=0, incremental=False) is None


def _new_repo(tmp_path: Path, name: str) -> Path:
    root = tmp_path / name
    root.mkdir()
    bootstrap_repository(root, repo_name=name)
    return root


def test_incremental_build_with_few_changes_reuses_the_scorecard(tmp_path, monkeypatch):
    repo = _new_repo(tmp_path, "quality_cumulative")
    for i in range(250):
        (repo / "pkg").mkdir(exist_ok=True)
        (repo / "pkg" / f"m{i}.py").write_text(
            f"def fn_{i}():\n    return {i}\n", encoding="utf-8",
        )

    first = sg.build_index(repo, incremental=False)
    assert first.quality_reused is False
    assert first.index_quality["measured_at"] == first.finished_at
    assert first.index_quality["changed_since_measured"] == 0

    calls: list[int] = []
    original = sg._index_quality_scorecard

    def tracked(*args, **kwargs):
        calls.append(1)
        return original(*args, **kwargs)

    monkeypatch.setattr(sg, "_index_quality_scorecard", tracked)

    def touch(index: int, value: int) -> None:
        (repo / "pkg" / f"m{index}.py").write_text(
            f"def fn_{index}():\n    return {value}\n", encoding="utf-8",
        )

    touch(0, 1000)
    second = sg.build_index(repo, incremental=True)
    assert second.files_changed == 1
    assert second.quality_reused is True and calls == []
    assert second.index_quality["measured_at"] == first.finished_at
    assert second.index_quality["finished_at"] == second.finished_at
    assert second.index_quality["changed_since_measured"] == 1
    assert second.index_quality["edges"] == first.index_quality["edges"]

    touch(1, 1001)
    third = sg.build_index(repo, incremental=True)
    assert third.quality_reused is True and calls == []
    assert third.index_quality["changed_since_measured"] == 2  # grows across builds
    assert third.index_quality["measured_at"] == first.finished_at

    touch(2, 1002)  # 3 of 250 files is over 1 %: measure again
    fourth = sg.build_index(repo, incremental=True)
    assert fourth.quality_reused is False and calls == [1]
    assert fourth.index_quality["measured_at"] == fourth.finished_at
    assert fourth.index_quality["changed_since_measured"] == 0

    touch(3, 1003)
    fifth = sg.build_index(repo, incremental=False)  # a full build always measures
    assert fifth.quality_reused is False and calls == [1, 1]


# ---------------------------------------------------------------------------
# C. nudge pace
# ---------------------------------------------------------------------------


class _FakeDaemon:
    def __init__(self, last_build_wall) -> None:
        import threading

        self._stop_event = threading.Event()
        self._last_build_wall = last_build_wall
        self.requests = 0

    def is_running(self) -> bool:
        return True

    def request_refresh(self) -> dict:
        self.requests += 1
        return {"ok": True}


def test_nudge_window_follows_the_last_build_duration(tmp_path, monkeypatch):
    now = time.monotonic()
    fake = _FakeDaemon((now, 40.0))  # a 40 s build that just ended: 120 s window
    monkeypatch.setattr(source_graph_daemon, "get_daemon", lambda _root: fake)
    monkeypatch.setattr(source_graph_daemon, "STALE_READ_NUDGE_COALESCE_SECONDS", 1.0)
    root = tmp_path / "paced"
    nudge = source_graph_daemon._nudge_refresh_on_stale_read

    assert nudge(root, "a.py", "stale", "h1") is False
    assert nudge(root, "a.py", "stale", "h1") is False  # refusal is not "seen"
    assert fake.requests == 0

    fake._last_build_wall = (time.monotonic() - 119.0, 40.0)
    assert nudge(root, "a.py", "stale", "h1") is False  # window counted from build end
    fake._last_build_wall = (time.monotonic() - 121.0, 40.0)
    assert nudge(root, "a.py", "stale", "h1") is True  # accepted after the window
    assert fake.requests == 1


def test_nudge_window_floor_is_the_coalesce_constant(tmp_path, monkeypatch):
    fake = _FakeDaemon((time.monotonic(), 0.05))  # 3 x 0.05 s is below the 1 s floor
    monkeypatch.setattr(source_graph_daemon, "get_daemon", lambda _root: fake)
    monkeypatch.setattr(source_graph_daemon, "STALE_READ_NUDGE_COALESCE_SECONDS", 1.0)
    root = tmp_path / "floor"
    nudge = source_graph_daemon._nudge_refresh_on_stale_read

    assert nudge(root, "a.py", "stale", "h1") is False
    fake._last_build_wall = (time.monotonic() - 1.5, 0.05)
    assert nudge(root, "a.py", "stale", "h1") is True


def test_daemon_records_the_wall_clock_of_its_finished_build(tmp_path):
    repo = _new_repo(tmp_path, "daemon_wall")
    (repo / "seed.py").write_text("def seeded():\n    return 1\n", encoding="utf-8")
    daemon = source_graph_daemon.SourceGraphDaemon(repo)
    assert daemon._last_build_wall is None
    try:
        daemon.start()
        assert daemon.wait_for_first_build(timeout=120.0)
        recorded = daemon._last_build_wall
        assert recorded is not None
        ended, duration = recorded
        assert 0.0 < duration < 120.0
        assert ended <= time.monotonic()
    finally:
        daemon.stop()


def _mcp_tool_edge_files(repo: Path) -> set[str]:
    conn = sg.connect(sg.resolve_db_path(repo), read_only=True)
    try:
        rows = conn.execute(
            "SELECT file_path FROM edges WHERE kind='calls' AND extractor=? "
            "AND dst_qualname='server.py.health_view'",
            (sg._MCP_TOOL_PROTOCOL_EXTRACTOR,),
        ).fetchall()
    finally:
        conn.close()
    return {str(row["file_path"]) for row in rows}


def test_unchanged_js_file_with_a_tool_protocol_edge_is_not_reparsed(tmp_path):
    repo = _new_repo(tmp_path, "mcp_js")
    (repo / "server.py").write_text(
        "def health_view():\n"
        "    return 1\n"
        "READONLY_TOOLS = {\n"
        '    "aiworkhub_dashboard_health": health_view,\n'
        "}\n",
        encoding="utf-8",
    )
    app = repo / "app.js"
    app.write_text(
        "function check() {\n"
        '  return client.callTool("aiworkhub_dashboard_health", {});\n'
        "}\n",
        encoding="utf-8",
    )
    sg.build_index(repo, incremental=False)
    assert _mcp_tool_edge_files(repo) == {"app.js"}

    report = sg.build_index(repo, incremental=True)
    assert report.files_changed == 0
    assert report.files_unchanged == report.files_seen
    assert _mcp_tool_edge_files(repo) == {"app.js"}

    app.write_text(app.read_text(encoding="utf-8") + "// touched\n", encoding="utf-8")
    report = sg.build_index(repo, incremental=True)
    assert report.files_changed == 1
    assert _mcp_tool_edge_files(repo) == {"app.js"}
