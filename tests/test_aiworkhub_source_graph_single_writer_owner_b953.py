"""B953 / NF-2026-01012: one durable cross-process Source Graph writer owner.

``index_write_lease`` is a nonblocking per-operation lease, so separate editor
host processes each started their own build for one repository. These tests
start REAL processes against one root and prove:

* two processes refreshing concurrently run exactly one build (counted by a
  build marker), in the single writer owner; the other process's request is
  queued to that owner and observed done;
* a killed owner leaves a stale lock that a new process takes over safely
  (keyed by pid plus start time) before completing the queued request;
* focus/body/bodygrep reads never wait on the writer lock;
* no writer state is written outside the repository.
"""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import textwrap
import threading
import time
from pathlib import Path

import pytest

_SRC = Path(__file__).resolve().parents[1] / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from aiworkhub import (  # noqa: E402
    platform_io,
    runtime_temp,
    source_graph,
    source_graph_writer,
    task_store,
)

# Hang-guard deadline only (not a timing assertion); bounds a genuine hang. Every wait
# polls observable lock/queue state; the bound is scaled for a loaded host
# (NF-2026-02643) so a post-promotion sweep under load does not read as a hang.
_HANG_GUARD_BASE_SECONDS = 120.0
# Assume a loaded host at least this much slower than idle; a POSIX load average can
# raise it, and AIWORKHUB_TEST_DEADLINE_SCALE can too; never above _MAX_DEADLINE_SCALE.
_LOADED_HOST_FACTOR = 3.0
_MAX_DEADLINE_SCALE = 10.0
_SCALE_ENV = "AIWORKHUB_TEST_DEADLINE_SCALE"
# How the child processes learn the same bound.
_HANG_ENV = "AIWORKHUB_B953_HANG_SECONDS"


def _deadline_scale() -> float:
    try:
        requested = float(os.environ.get(_SCALE_ENV) or 0.0)
    except ValueError:
        requested = 0.0
    load = 0.0
    getloadavg = getattr(os, "getloadavg", None)  # absent on Windows
    if getloadavg is not None:
        try:
            load = getloadavg()[0] / (os.cpu_count() or 1)
        except OSError:
            load = 0.0
    return min(_MAX_DEADLINE_SCALE, max(_LOADED_HOST_FACTOR, requested, 1.0 + load))


_HANG_GUARD_SECONDS = _HANG_GUARD_BASE_SECONDS * _deadline_scale()

# One editor host: a real SourceGraphDaemon in its own process whose build is
# replaced by a marker-writing fake (thread execution keeps it in-process).
_CHILD = textwrap.dedent(
    """
    import json, os, sys, time
    from datetime import datetime, timezone
    from pathlib import Path

    root, scenario = Path(sys.argv[1]), sys.argv[2]
    markers, out = Path(sys.argv[3]), Path(sys.argv[4])
    request_id = sys.argv[5] if len(sys.argv) > 5 else ""
    # The interpreter's own pid: a Windows venv launcher is a separate parent.
    out.with_suffix(".pid").write_text(str(os.getpid()), encoding="utf-8")
    os.environ["AIWORKHUB_SOURCE_GRAPH_BUILD_EXECUTION"] = "thread"
    from aiworkhub import source_graph, source_graph_daemon, source_graph_writer
    from aiworkhub import worker_ai_tools_mcp

    HANG = float(os.environ.get("AIWORKHUB_B953_HANG_SECONDS") or 120.0)

    def mark(kind):
        with open(markers / "builds.log", "a", encoding="utf-8") as stream:
            stream.write(f"{kind} {os.getpid()}\\n")
            stream.flush()
            os.fsync(stream.fileno())

    def fake_build(repo_root, *, incremental=True, db_path=None):
        if scenario == "hang":
            # Mid-build owner: holds the writer owner AND the per-operation
            # lease until the test kills this process.
            with source_graph.index_write_lease(Path(repo_root)):
                mark("start")
                time.sleep(HANG)
        mark("start")
        time.sleep(0.3)
        mark("end")
        return source_graph.BuildReport(
            repo_root=str(repo_root), db_path="fake.sqlite", incremental=incremental,
            files_seen=1, files_changed=1, files_unchanged=0, files_removed=0,
            entities_written=1, edges_written=0, errors=[],
            build_revision=f"b953-{os.getpid()}",
            finished_at=datetime.now(timezone.utc).isoformat(),
        )

    source_graph.build_index = fake_build
    source_graph.record_recommendation_roundtrip = lambda *_a, **_k: None
    worker_ai_tools_mcp.source_graph_recommendation_roundtrip_gate = (
        lambda _context: {"ok": True, "status": "ready"}
    )

    daemon = source_graph_daemon.SourceGraphDaemon(root, standby_wait_seconds=HANG)
    print("child-ready", os.getpid(), scenario, flush=True)
    daemon.start()
    deadline = time.monotonic() + HANG
    result = {"pid": os.getpid()}

    def snapshot():
        health = daemon.health()
        keys = ("status", "last_error", "running", "writer_owner", "refresh_consumer")
        print(json.dumps({key: health.get(key) for key in keys}, default=str), flush=True)

    try:
        if scenario == "hang":
            while time.monotonic() < deadline:
                snapshot()
                time.sleep(2.0)
            raise SystemExit("hang scenario was never killed")
        if not daemon.wait_for_first_build(timeout=HANG):
            raise SystemExit("first build attempt never finished")
        # Each later wait gets the whole bound, not what the first one left over.
        deadline = time.monotonic() + HANG
        if scenario == "refresh":
            reply = daemon.request_refresh()
            result["reply_reason"] = reply["reason"]
            while True:
                job = daemon.health()["refresh_job"] or {}
                if job.get("job_id") == reply["job_id"] and job.get("state") in (
                    "succeeded", "failed"
                ):
                    break
                if time.monotonic() > deadline:
                    raise SystemExit("refresh job never finished: " + json.dumps(job))
                time.sleep(0.05)
            result["job"] = job
        elif scenario == "serve":
            while True:
                record = source_graph_writer.read_request(root, request_id)
                if record.get("state") in source_graph_writer.TERMINAL_STATES:
                    break
                if time.monotonic() > deadline:
                    raise SystemExit("queued request never served: " + json.dumps(record))
                time.sleep(0.05)
            result["record"] = record
        result["writer_owner"] = daemon.health()["writer_owner"]
    finally:
        # NF-2026-02668: the stop shares the load-scaled bound too; a fixed 30 s stop
        # could overrun under sweep load and leave the owner record behind.
        daemon.stop(timeout=HANG)
    out.write_text(json.dumps(result), encoding="utf-8")
    """
)


@pytest.fixture
def processes():
    spawned: list[subprocess.Popen[str]] = []
    yield spawned
    for proc in spawned:
        if proc.poll() is None:
            _hard_kill(proc)
        log = getattr(proc, "b953_log", None)
        if log is not None:
            log.close()


def _init_repo(tmp_path: Path, name: str = "repo") -> Path:
    root = tmp_path / name
    root.mkdir()
    result = task_store.initialize_repository(root)
    assert result["ok"], result
    return root


def _spawn(processes, root: Path, scenario: str, markers: Path, out: Path, *extra: str):
    env = os.environ.copy()
    env["PYTHONPATH"] = os.pathsep.join(
        value for value in (str(_SRC), env.get("PYTHONPATH", "")) if value
    )
    env.pop(source_graph_writer.OWNER_TOKEN_ENV, None)
    # The child's standby and refresh waits share the parent's load-scaled bound.
    env[_HANG_ENV] = repr(_HANG_GUARD_SECONDS)
    # Child output goes to a file next to its result: an undrained pipe could
    # block the child, and the log names the cause when it fails.
    log_path = out.with_suffix(".log")
    log = log_path.open("w", encoding="utf-8")
    proc = subprocess.Popen(
        [sys.executable, "-c", _CHILD, str(root), scenario, str(markers), str(out), *extra],
        stdin=subprocess.DEVNULL,
        stdout=log,
        stderr=subprocess.STDOUT,
        text=True,
        env=env,
    )
    proc.b953_log = log  # type: ignore[attr-defined]
    proc.b953_log_path = log_path  # type: ignore[attr-defined]
    proc.b953_pid_path = out.with_suffix(".pid")  # type: ignore[attr-defined]
    processes.append(proc)
    return proc


def _published_pid(proc: subprocess.Popen[str]) -> int | None:
    path = getattr(proc, "b953_pid_path", None)
    if path is None:
        return None
    try:
        text = path.read_text(encoding="utf-8").strip()
    except OSError:
        return None
    return int(text) if text.isdigit() else None


def _real_pid(proc: subprocess.Popen[str]) -> int:
    """The child interpreter's own pid (a Windows venv launcher is its parent)."""
    _wait_until(lambda: _published_pid(proc) is not None, "child published its pid", [proc])
    pid = _published_pid(proc)
    assert pid is not None
    return pid


def _hard_kill(proc: subprocess.Popen[str]) -> None:
    """Kill the interpreter itself, as a crash would, then reap the launcher."""
    pid = _published_pid(proc)
    if pid is not None and pid != proc.pid:
        try:
            os.kill(pid, getattr(signal, "SIGKILL", signal.SIGTERM))
        except OSError:
            pass
    if proc.poll() is None:
        proc.kill()
    try:
        proc.wait(timeout=_HANG_GUARD_SECONDS)
    except subprocess.TimeoutExpired:
        pass


def _child_log(proc: subprocess.Popen[str]) -> str:
    try:
        return proc.b953_log_path.read_text(encoding="utf-8")[-6000:]  # type: ignore[attr-defined]
    except OSError as exc:
        return f"<log unavailable: {exc}>"


def _finish(proc: subprocess.Popen[str], out: Path) -> dict:
    proc.wait(timeout=_HANG_GUARD_SECONDS)
    assert proc.returncode == 0, f"child failed rc={proc.returncode}\n{_child_log(proc)}"
    return json.loads(out.read_text(encoding="utf-8"))


def _markers(markers: Path) -> list[tuple[str, int]]:
    try:
        lines = (markers / "builds.log").read_text(encoding="utf-8").splitlines()
    except FileNotFoundError:
        return []
    return [(kind, int(pid)) for kind, pid in (line.split() for line in lines if line)]


def _wait_until(predicate, what: str, processes=(), *, clean_exit_ok: bool = False) -> None:
    """Poll ``predicate`` until it holds under the load-scaled hang guard.

    A child exit fails the wait unless the state was reached as it exited; with
    ``clean_exit_ok`` a child that finished with rc 0 is expected (it is done) and
    only a failed exit, or every child gone without the state, fails it.
    """
    deadline = time.monotonic() + _HANG_GUARD_SECONDS
    while not predicate():
        exited = [proc for proc in processes if proc.poll() is not None]
        for proc in exited:
            if clean_exit_ok and proc.returncode == 0 and len(exited) < len(processes):
                continue
            if predicate():  # the state was reached as the child finished
                return
            pytest.fail(f"{what}: child exited rc={proc.returncode}\n{_child_log(proc)}")
        if time.monotonic() >= deadline:
            logs = "\n".join(_child_log(proc) for proc in processes)
            pytest.fail(f"timed out waiting for: {what}\n{logs}")
        time.sleep(0.05)


def _files_outside(tmp_path: Path, root: Path) -> set[str]:
    return {
        path.relative_to(tmp_path).as_posix()
        for path in tmp_path.rglob("*")
        if root not in path.parents and path != root
    }


def _queued_requesters(root: Path) -> set:
    """The requester pids of the refresh requests queued to the writer owner."""
    return {
        (record.get("requester") or {}).get("pid")
        for record in source_graph_writer.pending_requests(root)
    }


def test_two_processes_refreshing_one_root_run_exactly_one_build(tmp_path, processes):
    root = _init_repo(tmp_path)
    markers = tmp_path / "markers"
    markers.mkdir()
    outs = [tmp_path / "out-0.json", tmp_path / "out-1.json"]
    # A busy owner holds the repository while both editor hosts refresh, so
    # both refresh requests land in its queue before anyone may build. Every wait
    # below polls the writer's lock/queue state under the load-scaled hang guard
    # (NF-2026-02643), never a fixed elapsed-time window.
    busy = source_graph_writer.claim(root, "test:busy-owner")
    assert busy["owner"] is True
    try:
        children = [
            _spawn(processes, root, "refresh", markers, out) for out in outs
        ]
        pids = {_real_pid(proc) for proc in children}
        _wait_until(
            lambda: _queued_requesters(root) == pids,
            "each child's own refresh request queued to the owner",
            children,
        )
        assert len(source_graph_writer.pending_requests(root)) == 2
        assert _markers(markers) == [], "a non-owner process built"
    finally:
        source_graph_writer.release(root, "test:busy-owner")

    # Released: one child takes the owner lock and serves both queued requests; a
    # child that finished cleanly is done, so only a failed exit ends the wait early.
    _wait_until(
        lambda: source_graph_writer.pending_requests(root) == []
        and all(out.exists() for out in outs),
        "both queued refresh requests served and both children finished",
        children,
        clean_exit_ok=True,
    )
    results = [_finish(proc, out) for proc, out in zip(children, outs)]

    builds = _markers(markers)
    # Exactly one build, never overlapped, in exactly one process.
    assert [kind for kind, _pid in builds] == ["start", "end"], builds
    owner_pid = builds[0][1]
    assert builds[1][1] == owner_pid
    assert owner_pid in {_real_pid(proc) for proc in children}
    for result in results:
        assert result["job"]["state"] == "succeeded", result
        assert result["job"]["error"] == ""
    (requester,) = [result for result in results if result["pid"] != owner_pid]
    standby = requester["job"]["standby"]
    assert standby["resolved_by"] == "writer_owner_request"
    assert standby["served_by_pid"] == owner_pid
    record = source_graph_writer.read_request(root, standby["writer_request_id"])
    assert record["state"] == source_graph_writer.STATE_SUCCEEDED
    assert record["requester"]["pid"] == requester["pid"]
    assert record["claimed_by"]["pid"] == owner_pid
    assert record["outcome"]["owner_pid"] == owner_pid
    assert source_graph_writer.pending_requests(root) == []
    # The owner released its lock on exit.
    assert source_graph_writer.describe_owner(root)["pid"] is None
    # Only the test harness's own markers/results/logs live outside the repo.
    assert _files_outside(tmp_path, root) == {
        "markers", "markers/builds.log",
        "out-0.json", "out-1.json", "out-0.log", "out-1.log", "out-0.pid", "out-1.pid",
    }


def test_killed_owner_stale_lock_is_taken_over_and_queued_request_completed(
    tmp_path, processes,
):
    root = _init_repo(tmp_path)
    markers = tmp_path / "markers"
    markers.mkdir()
    queued = source_graph_writer.submit_request(root, origin="test:editor-host")
    owner = _spawn(processes, root, "hang", markers, tmp_path / "owner.json")
    try:
        owner_pid = _real_pid(owner)
        _wait_until(
            lambda: ("start", owner_pid) in _markers(markers),
            "owner started its build",
            [owner],
        )
        running = source_graph_writer.read_request(root, queued["request_id"])
        assert running["state"] == source_graph_writer.STATE_RUNNING
        assert running["claimed_by"]["pid"] == owner_pid
        live = source_graph_writer.describe_owner(root)
        assert live["pid"] == owner_pid
        assert live["liveness"] == source_graph_writer.LIVENESS_ALIVE
        contender = source_graph_writer.claim(root, "test:contender")
        assert contender["owner"] is False
        assert contender["reason"] == source_graph_writer.REASON_HELD
        assert contender["holder"]["pid"] == owner_pid
    finally:
        _hard_kill(owner)

    # The kill left a stale lock behind: the owner record still names the
    # dead owner, which is proven dead by pid plus start time.
    stale_path = source_graph_writer.runtime_dir(root) / source_graph_writer.OWNER_RECORD_FILE
    stale = json.loads(stale_path.read_text(encoding="utf-8"))
    assert stale["pid"] == owner_pid
    deadline = time.monotonic() + _HANG_GUARD_SECONDS
    while source_graph_writer.describe_owner(root)["liveness"] != (
        source_graph_writer.LIVENESS_DEAD
    ):
        assert time.monotonic() < deadline, "killed owner never observed dead"
        time.sleep(0.05)
    assert [r["request_id"] for r in source_graph_writer.pending_requests(root)] == [
        queued["request_id"]
    ]

    out = tmp_path / "successor.json"
    successor = _spawn(processes, root, "serve", markers, out, queued["request_id"])
    result = _finish(successor, out)
    successor_pid = result["pid"]

    record = result["record"]
    assert record["state"] == source_graph_writer.STATE_SUCCEEDED, record
    assert record["claimed_by"]["pid"] == successor_pid
    took_over = result["writer_owner"]["took_over_from"]
    assert took_over["pid"] == owner_pid
    assert took_over["start_ticks"] == stale["start_ticks"]
    assert took_over["liveness"] == source_graph_writer.LIVENESS_DEAD
    assert _markers(markers) == [
        ("start", owner_pid), ("start", successor_pid), ("end", successor_pid),
    ]
    assert source_graph_writer.describe_owner(root)["pid"] is None


def test_reads_never_wait_on_the_writer_lock(tmp_path, processes, monkeypatch):
    root = _init_repo(tmp_path)
    (root / "reader_probe.py").write_text(
        "def reader_probe_symbol():\n    return 'b953_needle_literal'\n", encoding="utf-8"
    )
    source_graph.build_index(root, incremental=False)
    markers = tmp_path / "markers"
    markers.mkdir()
    owner = _spawn(processes, root, "hang", markers, tmp_path / "owner.json")
    owner_pid = _real_pid(owner)
    _wait_until(
        lambda: ("start", owner_pid) in _markers(markers),
        "owner holds the writer lock mid-build",
        [owner],
    )
    assert source_graph_writer.describe_owner(root)["pid"] == owner_pid

    def writer_touched(*_args, **_kwargs):
        raise AssertionError("a read path consulted the writer owner")

    for name in ("claim", "foreign_owner", "describe_owner", "submit_request"):
        monkeypatch.setattr(source_graph_writer, name, writer_touched)
    results: dict[str, object] = {}
    errors: list[BaseException] = []

    def read_all() -> None:
        try:
            results["focus"] = source_graph.focus(root, "reader_probe_symbol", budget=8)
            results["body"] = source_graph.body_query(root, "reader_probe_symbol", budget=4)
            results["bodygrep"] = source_graph.bodygrep_query(
                root, "b953_needle_literal", budget=4
            )
        except BaseException as exc:  # noqa: BLE001 -- reported on the test thread
            errors.append(exc)

    reader = threading.Thread(target=read_all, daemon=True)
    reader.start()
    reader.join(timeout=_HANG_GUARD_SECONDS)
    assert not reader.is_alive(), "a read waited on the writer lock"
    assert errors == []
    assert owner.poll() is None, "the owner must still hold the lock during the reads"
    assert "reader_probe_symbol" in json.dumps(results["focus"], default=str)
    assert "reader_probe_symbol" in json.dumps(results["body"], default=str)
    assert "b953_needle_literal" in json.dumps(results["bodygrep"], default=str)


def test_stale_owner_is_keyed_by_pid_plus_start_time(tmp_path, processes):
    root = _init_repo(tmp_path)
    # The base interpreter (stdlib-only sleeper): no venv launcher in between,
    # so the recorded pid is exactly the live process.
    sleeper = subprocess.Popen(
        [getattr(sys, "_base_executable", sys.executable), "-c", "import time; time.sleep(120)"],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    processes.append(sleeper)
    ticks = runtime_temp.process_start_ticks(sleeper.pid)
    assert isinstance(ticks, int) and ticks > 0
    record_path = (
        source_graph_writer.runtime_dir(root, create=True)
        / source_graph_writer.OWNER_RECORD_FILE
    )
    record = {
        "schema_id": source_graph_writer.OWNER_SCHEMA_ID,
        "repo_root": str(root.resolve()),
        "pid": sleeper.pid,
        "start_ticks": ticks,
        "token": "f" * 32,
        "acquired_at": "2026-11-28T00:00:00+00:00",
        "took_over_from": None,
    }
    record_path.write_text(json.dumps(record), encoding="utf-8")

    # A live, exactly identified owner is never taken over, even with the OS
    # lock free, and a canonical build defers to it.
    refused = source_graph_writer.claim(root, "test:claimant")
    assert refused["owner"] is False
    assert refused["reason"] == "owner_record_alive_without_lock"
    assert source_graph_writer.foreign_owner(root)["pid"] == sleeper.pid
    with pytest.raises(
        source_graph.SourceGraphBuildInProgressError,
        match="source_graph_writer_owned_by_other_process",
    ):
        source_graph.build_index(root)

    # The same pid with another start time is a recycled pid: a dead owner.
    record_path.write_text(json.dumps({**record, "start_ticks": ticks + 1}), encoding="utf-8")
    assert source_graph_writer.foreign_owner(root) is None
    took = source_graph_writer.claim(root, "test:claimant")
    try:
        assert took["owner"] is True
        assert took["reason"] == source_graph_writer.REASON_TOOK_OVER
        assert took["took_over_from"]["pid"] == sleeper.pid
        assert took["took_over_from"]["start_ticks"] == ticks + 1
        # A second in-process claimant shares the one process-level owner.
        again = source_graph_writer.claim(root, "test:second")
        assert again["owner"] is True
        assert again["reason"] == source_graph_writer.REASON_ALREADY_OWNER
        assert source_graph_writer.release(root, "test:second") is True
        assert source_graph_writer.is_owner(root) is True
    finally:
        source_graph_writer.release(root, "test:claimant")
    assert source_graph_writer.is_owner(root) is False
    assert not record_path.exists()


def test_writer_state_never_leaves_the_repository(tmp_path):
    root = _init_repo(tmp_path)
    before = _files_outside(tmp_path, root)
    runtime = source_graph_writer.runtime_dir(root, create=True)
    assert runtime.is_relative_to(root.resolve() / ".aiworkhub")

    claimed = source_graph_writer.claim(root, "test:cycle")
    try:
        assert claimed["owner"] is True
        request = source_graph_writer.submit_request(root, origin="test:cycle")
        ids = source_graph_writer.claim_requests(root)
        assert ids == [request["request_id"]]
        assert source_graph_writer.finish_requests(
            root, ids, state=source_graph_writer.STATE_SUCCEEDED
        ) == 1
        assert source_graph_writer.read_request(root, request["request_id"])["state"] == (
            source_graph_writer.STATE_SUCCEEDED
        )
    finally:
        source_graph_writer.release(root, "test:cycle")
    assert _files_outside(tmp_path, root) == before

    written = {path.relative_to(runtime).as_posix() for path in runtime.rglob("*")}
    assert written >= {"owner.lock", "requests", "requests/done"}
    # Every byte of writer state sits inside the repository's runtime dir.
    assert all((runtime / name).resolve().is_relative_to(root.resolve()) for name in written)


def test_a_request_its_requester_is_reading_is_still_claimed_and_finished(tmp_path, monkeypatch):
    # Windows refuses to replace or delete a file someone has open, and a waiting
    # requester polls its own request file. An owner that skipped such a request
    # left it queued, so the requester built the same generation once more.
    monkeypatch.setattr(platform_io, "WINDOWS_REPLACE_RETRY_SECONDS", _HANG_GUARD_SECONDS)
    root = _init_repo(tmp_path)
    assert source_graph_writer.claim(root, "test:owner")["owner"] is True
    try:
        request_id = source_graph_writer.submit_request(root)["request_id"]
        path = source_graph_writer._requests_dir(root) / f"{request_id}.json"

        def while_read(action):
            reader = path.open("rb")
            closing = threading.Timer(0.2, reader.close)
            closing.start()
            try:
                return action()
            finally:
                closing.join()

        assert while_read(lambda: source_graph_writer.claim_requests(root)) == [request_id]
        assert while_read(
            lambda: source_graph_writer.finish_requests(
                root, [request_id], state=source_graph_writer.STATE_SUCCEEDED
            )
        ) == 1
        assert not path.exists()
    finally:
        source_graph_writer.release(root, "test:owner")


def test_runtime_directory_redirected_outside_the_repository_is_refused(tmp_path):
    root = _init_repo(tmp_path)
    outside = tmp_path / "outside"
    outside.mkdir()
    parent = root.joinpath(*source_graph_writer.RUNTIME_RELATIVE_PARTS[:-1])
    parent.mkdir(parents=True, exist_ok=True)
    link = parent / source_graph_writer.RUNTIME_RELATIVE_PARTS[-1]
    try:
        os.symlink(outside, link, target_is_directory=True)
    except (OSError, NotImplementedError) as exc:
        if os.name != "nt":
            pytest.skip(f"directory symlinks unavailable on this host: {exc}")
        # Windows without symlink privilege: a junction redirects the same way.
        import _winapi

        try:
            _winapi.CreateJunction(str(outside), str(link))
        except OSError as junction_exc:
            pytest.skip(f"neither symlink nor junction available: {exc}; {junction_exc}")

    with pytest.raises(
        source_graph_writer.WriterOwnerError, match="writer_runtime_outside_repository"
    ):
        source_graph_writer.claim(root, "test:escape")
    with pytest.raises(source_graph_writer.WriterOwnerError):
        source_graph_writer.submit_request(root)
    assert list(outside.iterdir()) == []
