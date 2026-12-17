"""NF-2026-02742: AIWorkHub refreshes the test-impact map itself.

A commit to a global invalidator sent every accept's neighbour stage to the structural
whole-file lane (``impact_map_stale_dependency:*``) until the next release cut. A stale or
unavailable impact lane now enqueues ONE whole-suite recorded refresh per (global
invalidator digest, HEAD); it runs only on a host with no heavy slot held or awaited, and
a partial or failed session leaves ``map.json`` byte-identical with a receipt naming why.

No test here runs the real suite: the drain gets an injected runner, and the one real
recorded run is a two-test tree under ``tmp_path``.
"""

from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from aiworkhub import accept_neighbour_tests as ant
from aiworkhub import host_heavy_slots
from aiworkhub import test_impact_recorder as recorder
from aiworkhub import test_impact_refresh as refresh
from aiworkhub import test_impact_select as select

ROOT = Path(__file__).resolve().parents[1]
SRC = str(Path(refresh.__file__).resolve().parents[1])
STALE = "impact_map_stale_dependency:src/aiworkhub/test_impact_recorder.py"
UNAVAILABLE = "impact_map_unavailable:map_missing"


def _git(root: Path, *args: str) -> str:
    done = subprocess.run(
        [
            "git", "-c", "user.name=nf02742", "-c", "user.email=nf02742@example.invalid",
            "-c", "commit.gpgsign=false", "-c", "core.autocrlf=false", *args,
        ],
        cwd=root, check=True, capture_output=True, text=True, timeout=60,
    )
    return done.stdout.strip()


@pytest.fixture
def git_ok(request: pytest.FixtureRequest, tmp_path_factory: pytest.TempPathFactory) -> None:
    """The suite's own probe (tests/conftest.py ``native_git_cwd_blocked``) decides: a
    sandbox that blocks native git in a temp working directory skips the repository-backed
    tests by name, never passes them. A tree without that conftest probes git once here."""
    try:
        blocked = bool(request.getfixturevalue("native_git_cwd_blocked"))
    except pytest.FixtureLookupError:
        try:
            _git(tmp_path_factory.mktemp("git_probe"), "init", "-q", "--template=")
            blocked = False
        except (OSError, subprocess.CalledProcessError):
            blocked = True
    if blocked:
        pytest.skip("native git in a temp working directory is blocked in this sandbox")


def _repo(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    (root / "tests").mkdir(parents=True)
    (root / "conftest.py").write_bytes(b"# root conftest\n")
    (root / "tests" / "test_a.py").write_bytes(b"def test_a():\n    assert True\n")
    _git(root, "init", "-q", "--template=")
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", "init")
    return root


def _plain_tree(tmp_path: Path) -> Path:
    """A tree with a tests/ directory and no git: enough for a run with an injected runner."""
    root = tmp_path / "plain"
    (root / "tests").mkdir(parents=True)
    return root


def _markers(root: Path) -> list[dict[str, Any]]:
    folder = refresh.refresh_directory(root) / refresh.KEYS_DIRECTORY_NAME
    return [json.loads(path.read_text(encoding="utf-8")) for path in sorted(folder.glob("*.json"))]


def _fake_clock() -> tuple[Any, Any]:
    now = [0.0]

    def clock() -> float:
        return now[0]

    def sleep(seconds: float) -> None:
        now[0] += float(seconds)

    return clock, sleep


def _merged_output() -> str:
    return f"2 passed\n{select.SHARD_REPORT_PREFIX}{json.dumps({'written': 1, 'failed': 0})}\n"


def _no_start(_target: Any) -> None:
    return None


def _fixed_key(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """``refresh_key`` answers the key in the returned box: no git needed for queueing."""
    box = ["k" * 32]
    monkeypatch.setattr(refresh, "refresh_key", lambda _root: (box[0], "a" * 40, "d" * 64))
    return box


def test_one_stale_state_enqueues_exactly_one_refresh(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _plain_tree(tmp_path)
    key = _fixed_key(monkeypatch)
    started: list[Any] = []

    first = refresh.request_refresh(root, STALE, start=started.append)
    assert first["enqueued"] is True and first["drain_scheduled"] is True
    # A second stale (or unavailable) answer for the same key enqueues nothing.
    again = refresh.request_refresh(root, UNAVAILABLE, start=started.append)
    assert again["enqueued"] is False and again["reason"] == "already_enqueued"
    assert again["key"] == first["key"]
    assert len(_markers(root)) == 1
    # Only the two refresh lanes trigger; a fresh lane does not.
    assert refresh.request_refresh(root, "impact_map_fresh:2", start=started.append) == {
        "enqueued": False, "reason": "not_a_refresh_trigger",
    }
    # Another (global invalidator digest, HEAD) state is one more refresh.
    key[0] = "m" * 32
    moved = refresh.request_refresh(root, STALE, start=started.append)
    assert moved["enqueued"] is True and moved["key"] != first["key"]
    assert [marker["state"] for marker in _markers(root)] == [refresh.STATE_QUEUED] * 2


def test_the_key_follows_global_invalidators_and_head(tmp_path: Path, git_ok: None) -> None:
    root = _repo(tmp_path)
    first, _head, _digest = refresh.refresh_key(root)
    # A change that is no global invalidator keeps the key.
    (root / "tests" / "test_a.py").write_bytes(b"def test_a():\n    assert 1\n")
    assert refresh.refresh_key(root)[0] == first
    # A moved global invalidator is a new state.
    (root / "conftest.py").write_bytes(b"# edited conftest\n")
    moved = refresh.refresh_key(root)[0]
    assert moved != first
    # So is a new HEAD.
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", "next")
    assert refresh.refresh_key(root)[0] not in {first, moved}


def test_inside_a_pytest_session_nothing_is_enqueued_without_an_injected_start(tmp_path: Path) -> None:
    # The refresh's own whole-suite run drives accept paths; it must never start another.
    root = _plain_tree(tmp_path)
    assert refresh.request_refresh(root, STALE)["reason"] == "inside_pytest_session"
    assert ant.request_impact_refresh(root, STALE)["reason"] == "inside_pytest_session"
    assert _markers(root) == []


def test_finalization_neighbour_stage_requests_a_refresh_for_its_lane(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    seen: list[tuple[Path, str]] = []
    monkeypatch.setattr(
        ant, "select_neighbour_tests",
        lambda *_args, **_kwargs: SimpleNamespace(tests=(), lane_reason=STALE),
    )
    monkeypatch.setattr(
        refresh, "request_refresh",
        lambda root, reason, **_kwargs: seen.append((Path(root), reason)) or {"enqueued": True},
    )
    result = ant.run_finalization_neighbours(
        tmp_path, [], {}, [], run=lambda *_args: [], workspace=None, route_metadata={}
    )
    assert result is None
    assert seen == [(tmp_path, STALE)]


def test_no_refresh_runs_while_a_heavy_slot_is_held(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _plain_tree(tmp_path)
    _fixed_key(monkeypatch)
    slots = tmp_path / "slots"
    calls: list[list[str]] = []

    def runner(argv: Any, _cwd: Path, _log: Path) -> tuple[int, str]:
        calls.append(list(argv))
        return 0, _merged_output()

    assert refresh.request_refresh(root, STALE, start=_no_start)["enqueued"] is True
    held = host_heavy_slots.try_acquire(slots, count=4)
    assert held is not None
    try:
        clock, sleep = _fake_clock()
        receipt = refresh.drain(
            root, runner=runner, slots_dir=slots, sleep=sleep, clock=clock,
            max_idle_wait=90.0, poll=30.0,
        )
    finally:
        held.release()
    assert calls == []
    assert receipt is not None and receipt["outcome"] == refresh.OUTCOME_FAILED
    assert receipt["reason"].startswith("host_never_idle:host_slot_hold:")
    assert not (root / ".aiworkhub" / "runtime" / "test_impact" / "map.json").exists()

    # The key was released, so the next stale answer enqueues it and an idle host runs it.
    assert refresh.request_refresh(root, STALE, start=_no_start)["enqueued"] is True
    clock, sleep = _fake_clock()
    receipt = refresh.drain(
        root, runner=runner, slots_dir=slots, sleep=sleep, clock=clock,
        max_idle_wait=90.0, poll=30.0,
    )
    assert len(calls) == 1
    assert receipt is not None and receipt["outcome"] == refresh.OUTCOME_MERGED
    assert receipt["host_wait_seconds"] == 0.0
    # The slot was released after the run, and the key is done: a third answer is not queued.
    assert host_heavy_slots.live_tickets(slots) == []
    assert [marker["state"] for marker in _markers(root)] == [refresh.OUTCOME_MERGED]
    third = refresh.request_refresh(root, STALE, start=_no_start)
    assert third["enqueued"] is False and third["reason"] == "already_refreshed_for_key"


def test_the_run_uses_the_recorder_headroom_workers_and_a_removed_scratch_basetemp(
    tmp_path: Path,
) -> None:
    root = _plain_tree(tmp_path)
    seen: dict[str, Any] = {}

    def runner(argv: Any, cwd: Path, _log: Path) -> tuple[int, str]:
        basetemp = Path(next(arg for arg in argv if arg.startswith("--basetemp="))[11:])
        basetemp.mkdir(parents=True)
        (basetemp / "left.txt").write_text("x", encoding="utf-8")
        seen.update(argv=list(argv), cwd=cwd, basetemp=basetemp)
        return 0, _merged_output()

    receipt = refresh.run_refresh(root, key="k1", trigger=STALE, runner=runner, workers=3)
    argv = seen["argv"]
    assert argv[argv.index("-p") + 1] == refresh.RECORDER_PLUGIN
    assert argv[argv.index("-n") + 1] == "3" and argv[-1] == "tests"
    assert seen["cwd"] == root.resolve()
    assert seen["basetemp"].is_relative_to(root.resolve() / select.SCRATCH_DIRECTORY)
    assert not seen["basetemp"].exists() and receipt["basetemp_removed"] is True
    for field in ("started_at", "finished_at", "exit_code", "outcome", "reason"):
        assert field in receipt, field
    on_disk = json.loads(
        (refresh.refresh_directory(root) / refresh.RECEIPT_FILE_NAME).read_text(encoding="utf-8")
    )
    assert on_disk["outcome"] == refresh.OUTCOME_MERGED and on_disk["exit_code"] == 0


@pytest.mark.parametrize("cores", [2, 4, 8, 16, 64])
def test_worker_count_comes_from_the_core_count_and_never_takes_every_core(cores: int) -> None:
    workers = refresh.worker_count(cores)
    assert 1 <= workers < cores
    assert refresh.worker_count(1) == 1
    assert refresh.worker_count(16) == 12


def test_a_failed_run_writes_a_receipt_and_keeps_the_map(tmp_path: Path) -> None:
    root = _plain_tree(tmp_path)
    map_path = select.map_directory(root) / select.MAP_FILE_NAME
    map_path.parent.mkdir(parents=True)
    map_path.write_bytes(b'{"schema_id": "old"}\n')

    def broken(_argv: Any, _cwd: Path, _log: Path) -> tuple[int, str]:
        raise OSError("cannot start")

    receipt = refresh.run_refresh(root, key="k2", runner=broken)
    assert receipt["outcome"] == refresh.OUTCOME_FAILED
    assert receipt["reason"] == "run_failed:OSError" and receipt["exit_code"] is None
    assert map_path.read_bytes() == b'{"schema_id": "old"}\n'
    assert receipt["map_sha256_before"] == receipt["map_sha256_after"]

    # A run whose recorder never confirmed a merge is failed too, never merged.
    unconfirmed = refresh.run_refresh(root, key="k3", runner=lambda *_args: (0, "1 passed\n"))
    assert unconfirmed["outcome"] == refresh.OUTCOME_FAILED
    assert unconfirmed["reason"] == "merge_unconfirmed:exit_code:0"


def _tiny_runner(extra: list[str]) -> Any:
    """The refresh's own argv on a tiny tree: no xdist, no per-test timeout plugin."""

    def runner(argv: Any, cwd: Path, log: Path) -> tuple[int | None, str]:
        plain = [arg for arg in argv if not arg.startswith("--timeout=")]
        width = plain.index("-n")
        del plain[width : width + 2]
        quiet = plain.index("-q") + 1
        plain[quiet:quiet] = ["-p", "no:cacheprovider", *extra]
        return refresh._run_pytest(plain, cwd, log)

    return runner


def test_a_partial_session_never_overwrites_the_map(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tree = tmp_path / "tiny"
    (tree / "tests").mkdir(parents=True)
    (tree / "pytest.ini").write_text("[pytest]\ntestpaths = tests\n", encoding="utf-8")
    (tree / "tests" / "test_tiny.py").write_text(
        "def test_one():\n    assert True\n\n\ndef test_two():\n    assert True\n",
        encoding="utf-8",
    )
    monkeypatch.delenv("PYTEST_ADDOPTS", raising=False)
    monkeypatch.setenv(
        "PYTHONPATH", os.pathsep.join(part for part in (SRC, os.environ.get("PYTHONPATH", "")) if part)
    )
    map_path = select.map_directory(tree) / select.MAP_FILE_NAME

    merged = refresh.run_refresh(tree, key="whole", runner=_tiny_runner([]))
    assert merged["outcome"] == refresh.OUTCOME_MERGED, merged["output_tail"]
    assert merged["tests"] == 2
    before = map_path.read_bytes()

    partial = refresh.run_refresh(tree, key="narrow", runner=_tiny_runner(["-k", "test_one"]))
    assert partial["outcome"] == refresh.OUTCOME_PARTIAL, partial["output_tail"]
    assert partial["reason"].startswith(select.PARTIAL_SESSION_REASON)
    assert partial["exit_code"] == 0
    assert map_path.read_bytes() == before
    receipt = json.loads(
        (refresh.refresh_directory(tree) / refresh.RECEIPT_FILE_NAME).read_text(encoding="utf-8")
    )
    assert receipt["outcome"] == refresh.OUTCOME_PARTIAL and receipt["key"] == "narrow"
    assert receipt["started_at"] and receipt["finished_at"]


def _recorded_map(root: Path, content_of: dict[str, bytes], commit: str) -> Path:
    map_path = select.map_directory(root) / select.MAP_FILE_NAME
    map_path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "schema_id": select.SCHEMA_ID,
        "objects": [],
        "tests": {},
        "digests": {path: select.content_digest(data) for path, data in content_of.items()},
        "import_time": [],
        "import_reads": {},
        select.RECORDED_COMMIT_KEY: commit,
    }
    map_path.write_text(json.dumps(payload, sort_keys=True), encoding="utf-8")
    return map_path


def _release_cut() -> Any:
    loaded = sys.modules.get("aiworkhub_release_cut")
    if loaded is not None:
        return loaded
    spec = importlib.util.spec_from_file_location(
        "aiworkhub_release_cut", ROOT / "scripts" / "release_cut.py"
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def test_recorded_head_is_stamped_once_the_release_commit_holds_the_recorded_tree(
    tmp_path: Path, git_ok: None,
) -> None:
    root = _repo(tmp_path)
    (root / "VERSION").write_bytes(b"0.13.36\n")
    _git(root, "add", "VERSION")
    _git(root, "commit", "-q", "-m", "release: 0.13.36")
    before_bump = _git(root, "rev-parse", "HEAD")
    # The cut records after the bump rewrote a tracked release file, before the release commit.
    (root / "VERSION").write_bytes(b"0.13.37\n")
    recorded = {
        "conftest.py": (root / "conftest.py").read_bytes(),
        "tests/test_a.py": (root / "tests" / "test_a.py").read_bytes(),
        "VERSION": b"0.13.37\n",
    }
    map_path = _recorded_map(root, recorded, before_bump)
    assert recorder.stamp_recorded_head(root, before_bump) is None  # VERSION differs there
    untouched = map_path.read_bytes()

    _git(root, "add", "VERSION")
    _git(root, "commit", "-q", "-m", "release: 0.13.37")
    release_commit = _git(root, "rev-parse", "HEAD")
    head, why = _release_cut().stamp_impact_head(root, release_commit)
    assert (head, why) == (release_commit, "stamped")
    payload = json.loads(map_path.read_text(encoding="utf-8"))
    assert payload[select.RECORDED_HEAD_KEY] == release_commit
    assert payload[select.RECORDED_COMMIT_KEY] == release_commit
    assert select.recorded_head(payload) == release_commit
    assert untouched != map_path.read_bytes()

    # A map that does not describe the commit is left byte-identical.
    (root / "VERSION").write_bytes(b"0.13.38\n")
    _git(root, "commit", "-q", "-am", "drift")
    stamped = map_path.read_bytes()
    assert _release_cut().stamp_impact_head(root, _git(root, "rev-parse", "HEAD")) == (
        None, "not_verified",
    )
    assert map_path.read_bytes() == stamped
