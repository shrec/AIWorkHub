"""NF-2026-03131: the dashboard reader never stalls on the storage scan.

The reader is single-threaded (NF-2026-02287) and drains queued refreshers
inline after each reply; ``storage_observability._measure`` took ~100 s there.
Inside the fenced reader the measurement now runs in a polled child process.
Every child here is a tiny Python script that blocks until the test writes its
release file, then runs ``storage_observability.main`` with a deterministic
``_measure`` (or crashes / prints garbage, as the release file says).
"""

from __future__ import annotations

import collections
import importlib
import io
import json
import os
import sys
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from aiworkhub import dashboard_reader, repo_policy, storage_retention
from aiworkhub import storage_observability as so

SRC = str(Path(so.__file__).resolve().parent.parent)
# Deadlock guard only, not a performance bound.
PUBLISH_WAIT_SECONDS = 60.0
PREVIOUS_TOTAL = 111

FAKE_MEASURE = (
    "def fake_measure(root):\n"
    "    from pathlib import Path\n"
    "    from aiworkhub import storage_observability as so\n"
    "    size, files = so._tree_size(Path(root) / 'data')\n"
    "    return {\n"
    "        'scan_status': 'ready',\n"
    "        'scanned_at': '2026-12-24T00:00:00+00:00',\n"
    "        'repo_data_bytes': size,\n"
    "        'repo_data_files': files,\n"
    "        'managed_total_bytes': size,\n"
    "        'components': [{'id': 'data', 'bytes': size, 'files': files}],\n"
    "        'terminal_log_retention': {},\n"
    "        'errors': [],\n"
    "    }\n"
)

CHILD_TEMPLATE = (
    "import sys, time\n"
    "from pathlib import Path\n"
    "sys.path.insert(0, {src!r})\n"
    "release = Path(sys.argv[1])\n"
    "while not release.exists():\n"
    "    time.sleep(0.02)\n"
    "mode = release.read_text(encoding='utf-8').strip()\n"
    "if mode == 'crash':\n"
    "    sys.exit(3)\n"
    "if mode == 'garbage':\n"
    "    sys.stdout.write('not json\\n')\n"
    "    sys.exit(0)\n"
    "from aiworkhub import storage_observability as so\n"
    "namespace = {{}}\n"
    "exec({fake!r}, namespace)\n"
    "so._measure = namespace['fake_measure']\n"
    "sys.exit(so.main(sys.argv[2:]))\n"
)


def _fake_measure() -> Any:
    namespace: dict[str, Any] = {}
    exec(FAKE_MEASURE, namespace)  # noqa: S102 -- the same source the child runs
    return namespace["fake_measure"]


def _canonical_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    (repo / ".aiworkhub").mkdir(parents=True)
    (repo / ".aiworkhub" / "project.json").write_text("{}", encoding="utf-8")
    data = repo / "data"
    data.mkdir()
    (data / "a.bin").write_bytes(b"a" * 1000)
    (data / "b.bin").write_bytes(b"b" * 24)
    return repo.resolve()


@pytest.fixture
def reader(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Any:
    """A canonical repository with the reader's single-thread fence installed.

    Every attribute the fence replaces is registered with ``monkeypatch``
    first, so the fence is undone after the test.
    """
    from aiworkhub import dashboard

    repo = _canonical_repo(tmp_path)
    monkeypatch.setenv("AIWORKHUB_REPO_ROOT", str(repo))
    monkeypatch.setenv("AIWORKHUB_REPO", str(repo))
    monkeypatch.setattr(dashboard_reader, "_DEFERRED", collections.deque())
    for module_name in dashboard_reader.FENCED_THREAD_MODULES:
        module = importlib.import_module(module_name)
        monkeypatch.setattr(module, "threading", module.threading)
    monkeypatch.setattr(
        dashboard, "_snapshot_read_worker_limit", dashboard._snapshot_read_worker_limit
    )
    monkeypatch.setattr(repo_policy, "_POLLED_PROBE_THREAD_CLASS", None)
    so._reset_cache_for_tests()
    dashboard_reader.install_single_thread_fence()
    try:
        yield repo
    finally:
        dashboard_reader.stop_polled_work()
        so._reset_cache_for_tests()


def _use_blocking_child(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    """Make the measure child the blocking script; return its release file."""
    release = tmp_path / "release.txt"
    real = so._measure_child_argv
    script = CHILD_TEMPLATE.format(src=SRC, fake=FAKE_MEASURE)

    def argv(repo_root: Path, forced: bool) -> list[str]:
        # real argv: [python, -m, module, --measure, <repo>, (--force)]
        return [sys.executable, "-c", script, str(release), *real(repo_root, forced)[3:]]

    monkeypatch.setattr(so, "_measure_child_argv", argv)
    return release


def _seed_previous(repo: Path) -> str:
    """Due previous numbers in the in-process cache, as after an earlier refresh."""
    key = str(repo)
    with so._lock:
        so._loaded.add(key)
        so._cache[key] = {
            "scan_status": "ready",
            "scanned_at": "2026-12-23T00:00:00+00:00",
            "managed_total_bytes": PREVIOUS_TOTAL,
            "components": [],
            "terminal_log_retention": {},
            "errors": [],
            "_completed_monotonic": time.monotonic() - so.SCAN_TTL_SECONDS - 1.0,
        }
    return key


def _start_child(repo: Path) -> tuple[Any, Any]:
    """Queue the due refresh and drain once: returns (deferred job, measure child)."""
    so.snapshot(repo)
    assert len(dashboard_reader._DEFERRED) == 1
    started = time.monotonic()
    dashboard_reader.drain_deferred_work()
    # Returned while the child blocks: the drain never waited on it.
    assert time.monotonic() - started < PUBLISH_WAIT_SECONDS
    (job,) = list(dashboard_reader._DEFERRED)
    assert job.is_polling()
    child = job._pending
    assert isinstance(child, so._MeasureChild)
    assert child._process is not None and child._process.poll() is None
    assert str(repo) in so._running
    return job, child


def _drain_until_done(job: Any) -> None:
    deadline = time.monotonic() + PUBLISH_WAIT_SECONDS
    while job.is_polling():
        assert time.monotonic() < deadline, "measure child never finished"
        time.sleep(0.05)
        dashboard_reader.drain_deferred_work()
    assert not dashboard_reader._DEFERRED


def _assert_next_refresh_starts(repo: Path) -> None:
    """The key left ``_running`` and the next due refresh queues a new job."""
    key = str(repo)
    with so._lock:
        assert key not in so._running
        entry = so._cache.get(key)
        if entry is not None:
            entry["_completed_monotonic"] = time.monotonic() - so.SCAN_MAX_AGE_SECONDS - 1.0
        so._deferred_until.pop(key, None)
    dashboard_reader._DEFERRED.clear()
    so.snapshot(repo)
    assert key in so._running
    assert len(dashboard_reader._DEFERRED) == 1
    dashboard_reader._DEFERRED.clear()
    with so._lock:
        so._running.discard(key)


def _user_visible(entry: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in entry.items() if not k.startswith("_") and k != "scanned_at"}


# -- the reader answers while the child measures --------------------------------


def test_reader_answers_while_child_measures_then_publishes_in_process_numbers(
    reader: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = reader
    key = _seed_previous(repo)
    release = _use_blocking_child(monkeypatch, tmp_path)

    # Two requests through the reader's own loop: the first schedules the
    # refresh (the drain after its reply starts the child), the second is
    # answered while that child still blocks.
    requests = b"".join(
        json.dumps({"id": index, "tool": "storage", "arguments": {}}).encode() + b"\n"
        for index in (1, 2)
    )
    out = io.BytesIO()
    started = time.monotonic()
    assert dashboard_reader._serve_loop(
        io.BytesIO(requests), out, {"storage": lambda: so.snapshot(repo)}
    ) == 0
    assert time.monotonic() - started < PUBLISH_WAIT_SECONDS
    replies = [json.loads(line) for line in out.getvalue().splitlines()]
    assert [reply["id"] for reply in replies] == [1, 2]
    for reply in replies:
        # The previous numbers stay visible while the child runs.
        assert reply["result"]["managed_total_bytes"] == PREVIOUS_TOTAL
        assert reply["result"]["scan_status"] == "refreshing"
    (job,) = list(dashboard_reader._DEFERRED)
    assert job.is_polling()
    child = job._pending
    assert child._process.poll() is None, "the child must still be blocked"
    assert key in so._running
    # Nothing persisted yet; the snapshot keeps serving the previous numbers.
    assert so.snapshot(repo)["managed_total_bytes"] == PREVIOUS_TOTAL

    release.write_text("ready", encoding="utf-8")
    _drain_until_done(job)

    published = so.snapshot(repo)
    assert published["scan_status"] == "ready"
    assert key not in so._running
    expected = _fake_measure()(repo)
    assert expected["managed_total_bytes"] == 1024
    for name, value in _user_visible(expected).items():
        assert published[name] == value, name
    assert "_measure_seconds" not in published
    with so._lock:
        child_entry = dict(so._cache[key])
    assert so._valid_duration(child_entry.get("_measure_seconds")) is not None

    # The in-process path (no fence) over the same tree publishes the same numbers.
    monkeypatch.setattr(repo_policy, "_POLLED_PROBE_THREAD_CLASS", None)
    monkeypatch.setattr(so, "_measure", _fake_measure())
    assert so._refresh(key, repo) is None  # in-process: adopts the child's fresh result
    so.invalidate(repo)
    assert so._refresh(key, repo) is None  # forced: measures in-process
    with so._lock:
        in_process = dict(so._cache[key])
    assert _user_visible(in_process) == _user_visible(child_entry)


# -- every way a child ends clears the key --------------------------------------


def test_ending_the_reader_cancels_the_job_and_kills_the_child(
    reader: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _seed_previous(reader)
    _use_blocking_child(monkeypatch, tmp_path)
    _job, child = _start_child(reader)
    process = child._process

    assert dashboard_reader.stop_polled_work() == 1

    assert process.poll() is not None, "the measure child outlived the reader"
    assert not list((reader / ".aiworkhub").rglob("storage-measure-*.out"))
    with so._lock:
        # cancel() itself cleared the key; the previous numbers are untouched.
        assert str(reader) not in so._running
        assert so._cache[str(reader)]["managed_total_bytes"] == PREVIOUS_TOTAL
    _assert_next_refresh_starts(reader)


def test_a_child_past_the_lock_bound_is_stopped_and_named(
    reader: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _seed_previous(reader)
    _use_blocking_child(monkeypatch, tmp_path)
    monkeypatch.setattr(so, "MEASURE_LOCK_STALE_SECONDS", 0.3)
    job, child = _start_child(reader)
    process = child._process

    time.sleep(0.5)
    _drain_until_done(job)

    assert process.poll() is not None
    with so._lock:
        entry = dict(so._cache[str(reader)])
    assert entry["errors"] == ["storage_scan_failed:measure_child_timeout"]
    _assert_next_refresh_starts(reader)


def test_busy_measure_lock_backs_off_and_keeps_previous_numbers(
    reader: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    key = _seed_previous(reader)
    release = _use_blocking_child(monkeypatch, tmp_path)
    # Held by a live process other than the child: this test process.
    lock = reader / so.MEASURE_LOCK_RELATIVE_PATH
    lock.parent.mkdir(parents=True, exist_ok=True)
    lock.write_bytes(json.dumps({
        "pid": os.getpid(), "acquired_at_epoch": time.time(), "nonce": "peer",
    }).encode("ascii"))
    release.write_text("ready", encoding="utf-8")
    so.snapshot(reader)
    (job,) = list(dashboard_reader._DEFERRED)
    dashboard_reader.drain_deferred_work()
    _drain_until_done(job)

    with so._lock:
        assert key not in so._running
        assert so._deferred_until[key] > time.monotonic()
    assert so.snapshot(reader)["managed_total_bytes"] == PREVIOUS_TOTAL
    assert not dashboard_reader._DEFERRED, "a busy lock is retried only after the backoff"
    _assert_next_refresh_starts(reader)


@pytest.mark.parametrize(
    ("mode", "error"),
    [
        ("crash", "storage_scan_failed:measure_child_exit_3"),
        ("garbage", "storage_scan_failed:measure_child_output_malformed"),
    ],
    ids=["crashed_child", "unreadable_output"],
)
def test_a_failed_child_publishes_a_named_error(
    reader: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str, error: str
) -> None:
    key = _seed_previous(reader)
    release = _use_blocking_child(monkeypatch, tmp_path)
    job, child = _start_child(reader)
    process = child._process

    release.write_text(mode, encoding="utf-8")
    _drain_until_done(job)

    assert process.poll() is not None
    with so._lock:
        entry = dict(so._cache[key])
    assert entry["scan_status"] == "error"
    assert entry["errors"] == [error]
    _assert_next_refresh_starts(reader)


def test_an_unreadable_child_output_publishes_a_named_error(
    reader: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    key = _seed_previous(reader)
    release = _use_blocking_child(monkeypatch, tmp_path)
    job, child = _start_child(reader)
    process = child._process

    def unreadable(_path: Path, _limit: int | None = None) -> bytes:
        raise OSError("output file unreadable")

    monkeypatch.setattr(repo_policy, "_read_probe_output", unreadable)
    release.write_text("ready", encoding="utf-8")
    _drain_until_done(job)

    assert process.poll() is not None
    with so._lock:
        entry = dict(so._cache[key])
    assert entry["errors"] == ["storage_scan_failed:measure_child_output_unreadable"]
    assert not list((reader / ".aiworkhub").rglob("storage-measure-*.out"))
    _assert_next_refresh_starts(reader)


def test_ready_without_a_newer_persisted_result_is_an_error(
    reader: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    key = _seed_previous(reader)
    child = so._MeasureChild(key, reader, tmp_path / "runtime", forced=True)
    with so._lock:
        so._running.add(key)
    # The child said ready, but no persisted result newer than its start exists.
    child._finish(child._result(b'{"status": "ready"}\n'))
    with so._lock:
        entry = dict(so._cache[key])
    assert entry["errors"] == ["storage_scan_failed:measure_child_result_missing"]
    _assert_next_refresh_starts(reader)


# -- without the fence or the cache dir nothing changes ---------------------------


def test_without_the_reader_fence_refresh_measures_in_process(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _canonical_repo(tmp_path)
    calls: list[Path] = []
    fake = _fake_measure()
    monkeypatch.setattr(so, "_measure", lambda root: calls.append(root) or fake(root))
    monkeypatch.setattr(repo_policy, "_POLLED_PROBE_THREAD_CLASS", None)
    so._reset_cache_for_tests()
    try:
        key = str(repo)
        with so._lock:
            so._running.add(key)
        assert so._refresh(key, repo) is None
        assert calls == [repo]
        assert key not in so._running
        assert so._cache[key]["managed_total_bytes"] == 1024
    finally:
        so._reset_cache_for_tests()


def test_fenced_reader_without_cache_dir_measures_in_process(
    reader: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert repo_policy._reader_fence_active()
    repo = tmp_path / "plain"
    (repo / "data").mkdir(parents=True)
    (repo / "data" / "x.bin").write_bytes(b"x" * 10)
    repo = repo.resolve()
    calls: list[Path] = []
    fake = _fake_measure()
    monkeypatch.setattr(so, "_measure", lambda root: calls.append(root) or fake(root))
    monkeypatch.setattr(
        so, "_measure_child_argv", lambda *_a: pytest.fail("no child without a cache dir")
    )
    key = str(repo)
    with so._lock:
        so._running.add(key)
    assert so._refresh(key, repo) is None
    assert calls == [repo]
    assert key not in so._running
    assert so._cache[key]["managed_total_bytes"] == 10


# -- the card-lineage scan runs once per measurement -------------------------------


class _FakeManager:
    def __init__(self, repo: Path) -> None:
        self.process_log_path = repo / "process_events.jsonl"
        self.process_log_path.write_text("", encoding="utf-8")

    def _latest_by_request(self) -> dict[str, Any]:
        return {}

    def _active_request_ids(self, _latest: Any) -> set[str]:
        return set()


def test_measure_scans_card_lineage_exactly_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from aiworkhub import process_launcher

    repo = _canonical_repo(tmp_path)
    base = repo / ".aiworkhub" / "runtime" / "worktrees"
    base.mkdir(parents=True)
    scans: list[Path] = []
    lineage = ({"req-live": "live_worker"}, True, {}, set(), set())
    monkeypatch.setattr(
        storage_retention,
        "_protected_attempt_ids",
        lambda root: scans.append(root) or storage_retention._copy_lineage(lineage),
    )
    monkeypatch.setattr(
        storage_retention,
        "_janitor_protected_attempt_ids",
        lambda _root: pytest.fail("the report must reuse the measurement's scan"),
    )
    monkeypatch.setattr(storage_retention, "configured_worktree_root", lambda _root: base)
    monkeypatch.setattr(
        storage_retention,
        "repo_storage_footprint",
        lambda _root: {
            "scan": {"worktrees": [], "base": str(base), "summary": {}},
            "observed_total_bytes": 0,
            "global_worktree_bytes": 0,
        },
    )
    monkeypatch.setattr(storage_retention, "list_batches", lambda _root: {"batches": []})
    monkeypatch.setattr(so.worktree_storage, "scan_worktree_registrations", lambda _root: {})
    monkeypatch.setattr(
        so.terminal_log_retention, "preview", lambda *_a, **_k: {"ok": True}
    )
    monkeypatch.setattr(so.terminal_log_retention, "list_batches", lambda _root: {"batches": []})
    monkeypatch.setattr(so.task_retention, "preview", lambda _root: {"ok": True})
    monkeypatch.setattr(so.task_retention, "list_batches", lambda _root: {"batches": []})
    monkeypatch.setattr(process_launcher, "ProcessManager", lambda repo: _FakeManager(repo))
    contexts: list[dict[str, Any]] = []

    def rows(_root: Path, _base: Path, ctx: dict[str, Any], _now: float) -> Any:
        contexts.append(ctx)
        return [], False

    monkeypatch.setattr(storage_retention, "_orphan_tree_rows", rows)

    measured = so._measure(repo)

    assert measured["scan_status"] == "ready"
    assert scans == [repo]
    assert len(contexts) == 1
    assert contexts[0]["protected"] == {"req-live": "live_worker"}
    assert contexts[0]["verified"] is True


def test_destructive_callers_keep_their_own_fresh_scan(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from aiworkhub import process_launcher

    repo = _canonical_repo(tmp_path)
    base = repo / ".aiworkhub" / "runtime" / "worktrees"
    base.mkdir(parents=True)
    monkeypatch.setattr(process_launcher, "ProcessManager", lambda repo: _FakeManager(repo))
    received: list[Any] = []

    class _Stop(Exception):
        pass

    def liveness(_root: Path, _manager: Any, **kwargs: Any) -> Any:
        # The delete paths call it exactly as before: no lineage keyword at all.
        assert "lineage" not in kwargs
        received.append(kwargs.get("lineage"))
        raise _Stop

    monkeypatch.setattr(storage_retention, "_janitor_liveness", liveness)
    for step in (
        lambda: storage_retention._janitor_orphan_trees(repo, base, 0.0),
        lambda: storage_retention._janitor_validation_trees(repo, base, 0.0),
        lambda: storage_retention._janitor_base_pins(repo),
    ):
        with pytest.raises(_Stop):
            step()
    assert received == [None, None, None]

    # With no lineage passed, the liveness read runs the janitor's own scan.
    monkeypatch.undo()
    scans: list[Path] = []
    monkeypatch.setattr(
        storage_retention,
        "_janitor_protected_attempt_ids",
        lambda root: scans.append(root) or ({}, True, {}, set(), set()),
    )
    ctx = storage_retention._janitor_liveness(repo, _FakeManager(repo))
    assert scans == [repo] and ctx["verified"] is True


# -- adaptive age ------------------------------------------------------------------


def test_stale_age_follows_the_measured_duration() -> None:
    assert so._stale_after({}) == so.SCAN_TTL_SECONDS
    assert so._stale_after({"_measure_seconds": 1.0}) == so.SCAN_TTL_SECONDS
    assert so._stale_after({"_measure_seconds": 100.0}) == 2000.0
    assert so._stale_after({"_measure_seconds": 1000.0}) == 3600.0
    assert so._stale_after({"_measure_seconds": float("nan")}) == so.SCAN_TTL_SECONDS
    assert so._stale_after({"_measure_seconds": True}) == so.SCAN_TTL_SECONDS


def test_snapshot_reuses_a_slow_measurement_until_its_age_and_invalidation_forces(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _canonical_repo(tmp_path)
    key = str(repo)
    started: list[Any] = []

    class _Thread:
        def __init__(self, **kwargs: Any) -> None:
            self.kwargs = kwargs

        def start(self) -> None:
            started.append(self.kwargs)

    monkeypatch.setattr(so, "threading", SimpleNamespace(Thread=_Thread))
    so._reset_cache_for_tests()
    try:
        with so._lock:
            so._loaded.add(key)
            so._cache[key] = {
                "scan_status": "ready",
                "managed_total_bytes": 5,
                "errors": [],
                "_measure_seconds": 100.0,
                "_completed_monotonic": time.monotonic() - 1000.0,
            }
        served = so.snapshot(repo)
        assert started == []  # 1000 s < 20 x 100 s
        assert served["scan_status"] == "ready" and "_measure_seconds" not in served

        with so._lock:
            so._cache[key]["_completed_monotonic"] = time.monotonic() - 2001.0
        so.snapshot(repo)
        assert len(started) == 1
        with so._lock:
            so._running.discard(key)
            so._cache[key]["_completed_monotonic"] = time.monotonic()
        so.invalidate(repo)
        with so._lock:
            so._loaded.add(key)
        so.snapshot(repo)
        assert len(started) == 2
    finally:
        so._reset_cache_for_tests()


def test_persisted_duration_round_trips_and_an_old_file_keeps_the_ttl(tmp_path: Path) -> None:
    repo = _canonical_repo(tmp_path)
    measured = {**_fake_measure()(repo), "_measure_seconds": 100.0}
    so._persist(repo, measured)
    loaded = so._load_persisted(repo)
    assert loaded["_measure_seconds"] == 100.0
    assert so._stale_after(loaded) == 2000.0
    envelope = json.loads((repo / so.PERSISTED_CACHE_RELATIVE_PATH).read_bytes())
    assert "_measure_seconds" not in envelope["payload"]
    assert "measure_seconds" not in envelope["payload"]

    # An older-than-TTL file within 20 x duration is still adopted.
    envelope["completed_at_epoch"] = time.time() - (so.SCAN_TTL_SECONDS + 60.0)
    (repo / so.PERSISTED_CACHE_RELATIVE_PATH).write_text(json.dumps(envelope), encoding="utf-8")
    assert so._fresh_persisted(repo)

    # A file written before the duration existed ages exactly as before.
    del envelope["measure_seconds"]
    (repo / so.PERSISTED_CACHE_RELATIVE_PATH).write_text(json.dumps(envelope), encoding="utf-8")
    loaded = so._load_persisted(repo)
    assert "_measure_seconds" not in loaded
    assert so._stale_after(loaded) == so.SCAN_TTL_SECONDS
    assert so._fresh_persisted(repo) == {}
