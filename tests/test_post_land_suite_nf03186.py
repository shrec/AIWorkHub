"""The whole suite of HEAD runs in idle time, yields to work and resumes (NF-2026-03186)."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import pytest

_SRC = Path(__file__).resolve().parents[1] / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from aiworkhub import host_job, post_land_suite as pls  # noqa: E402
from aiworkhub import task_reconciler  # noqa: E402

FAKE_SUITE = """\
import sys

bad = [a for a in sys.argv[1:] if "bad" in a]
for a in bad:
    print(f"FAILED {a}::test_x - assert 0")
if "--crash" in sys.argv:
    sys.exit(3)
if bad:
    print(f"{len(bad)} failed, 1 passed in 0.10s")
    sys.exit(1)
print("3 passed in 0.10s")
"""


def _git(repo: Path, *args: str) -> str:
    done = subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True, text=True)
    return done.stdout.strip()


def _commit(repo: Path, name: str, text: str = "x\n") -> None:
    path = repo / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    _git(repo, "add", name)
    _git(repo, "commit", "-q", "-m", f"add {name}")


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    root.mkdir()
    _git(root, "init", "-q")
    _git(root, "config", "user.email", "t@example.invalid")
    _git(root, "config", "user.name", "t")
    _git(root, "config", "commit.gpgsign", "false")
    _commit(root, "fake_suite.py", FAKE_SUITE)
    for name in ("tests/test_a.py", "tests/test_b.py", "tests/test_bad.py"):
        _commit(root, name)
    return root


class _Jobs:
    """Stands in for host_job.start/status/discard_tree; records every call."""

    def __init__(self) -> None:
        self.starts: list[dict] = []
        self.state = "running"
        self.discarded: list[str] = []
        self.missing_tree = False
        self.start_delay = 0.0
        self._lock = threading.Lock()

    def start(self, root, steps=None, **kwargs):
        with self._lock:
            self.starts.append({"steps": steps, **kwargs})
            number = len(self.starts)
        time.sleep(self.start_delay)
        resumed = kwargs.get("resume_job_id")
        if resumed and self.missing_tree:
            raise host_job.HostJobError("host_job_tree_missing")
        return {"ok": True, "job_id": resumed or f"{number:032x}", "state": "queued"}

    def status(self, root, job_id, **_kwargs):
        return {"ok": True, "job_id": job_id, "state": self.state}

    def discard_tree(self, root, job_id):
        self.discarded.append(job_id)
        return {"ok": True}


@pytest.fixture
def env(repo: Path, monkeypatch):
    jobs = _Jobs()
    idle = {"why": None}
    monkeypatch.setattr(host_job, "start", jobs.start)
    monkeypatch.setattr(host_job, "status", jobs.status)
    monkeypatch.setattr(host_job, "discard_tree", jobs.discard_tree)
    monkeypatch.setattr(pls, "busy_reason", lambda _root: idle["why"])

    def configure(commands=None, **extra):
        commands = commands if commands is not None else [
            {"name": "suite", "argv": [sys.executable, "fake_suite.py"], "files": ["tests/test_[ab].py"]}
        ]
        path = pls.config_path(repo)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"commands": commands, "settle_seconds": 0, **extra}), encoding="utf-8")

    return SimpleNamespace(repo=repo, jobs=jobs, idle=idle, configure=configure)


@pytest.fixture
def bare(tmp_path: Path, monkeypatch):
    """A directory without git: the configuration and the runner need none."""
    jobs = _Jobs()
    monkeypatch.setattr(host_job, "start", jobs.start)
    (tmp_path / "fake_suite.py").write_text(FAKE_SUITE, encoding="utf-8")
    return SimpleNamespace(repo=tmp_path, jobs=jobs)


def _hand_run(bare, commands: list[dict]) -> Path:
    """A run description the tick would have written, for running the runner alone."""
    run_rec = {"commit": "c" * 40, "tree_id": "t" * 40, "previous_commit": None, "started_at": "now",
               "commands": commands, "chunk_files": 40}
    path = _run_path(bare.repo)
    pls._write_json(path, run_rec)
    return path


def _run_path(repo: Path) -> Path:
    return pls.run_dir(repo) / pls.RUN_FILE


def _last(repo: Path) -> dict:
    return json.loads((pls.run_dir(repo) / pls.LAST_FILE).read_text(encoding="utf-8"))


def _execute(repo: Path, **kwargs) -> dict:
    kwargs.setdefault("busy_fn", lambda _root: False)
    return pls.run(repo, _run_path(repo), tree=repo, **kwargs)


def _finish_run(env) -> dict:
    _execute(env.repo)
    env.jobs.state = "completed"
    return pls.tick(env.repo)


# --- configuration --------------------------------------------------------------------


def test_without_a_config_nothing_starts_and_nothing_is_created(bare):
    result = pls.tick(bare.repo)
    assert result == {"state": "off", "reason": "config_absent"}
    assert not pls.run_dir(bare.repo).exists()
    assert bare.jobs.starts == []


@pytest.mark.parametrize(
    ("text", "reason"),
    [
        ("{not json", "config_unreadable"),
        ("[]", "config_unreadable"),
        ('{"commands": []}', "no_commands"),
        ("{}", "no_commands"),
        ('{"commands": [{"name": "a", "argv": "pytest"}]}', "config_invalid"),
        ('{"commands": [{"name": "a b", "argv": ["x"]}]}', "config_invalid"),
        ('{"commands": [{"name": "a", "argv": ["x"], "files": []}]}', "config_invalid"),
        ('{"commands": [{"name": "a", "argv": ["x"]}], "chunk_files": 0}', "config_invalid"),
        ('{"commands": [{"name": "a", "argv": ["x"]}, {"name": "a", "argv": ["y"]}]}', "config_invalid"),
    ],
)
def test_an_unreadable_or_invalid_config_is_off_with_a_readable_reason(bare, text, reason):
    path = pls.config_path(bare.repo)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    result = pls.tick(bare.repo)
    assert result["state"] == "off"
    assert result["reason"].startswith(reason)
    assert bare.jobs.starts == []


def test_an_oversized_config_is_off(bare):
    path = pls.config_path(bare.repo)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(" " * (pls.CONFIG_MAX_BYTES + 1), encoding="utf-8")
    assert pls.tick(bare.repo) == {"state": "off", "reason": "config_too_large"}


def test_a_valid_config_loads_with_the_host_job_argv_check(bare):
    path = pls.config_path(bare.repo)
    path.parent.mkdir(parents=True, exist_ok=True)
    command = {"name": "suite", "argv": [sys.executable, "-m", "pytest", "-q"], "files": ["tests/*.py"],
               "resources": {"ram_gb": 2, "cores": 2, "gpu": 0}}
    path.write_text(json.dumps({"commands": [command]}), encoding="utf-8")
    config, reason = pls.load_config(bare.repo)
    assert reason == ""
    assert config["settle_seconds"] == pls.DEFAULT_SETTLE_SECONDS
    assert config["chunk_files"] == pls.DEFAULT_CHUNK_FILES
    assert config["commands"][0]["argv"] == command["argv"]
    assert config["commands"][0]["resources"]["cores"] == 2


def test_the_step_argv_is_accepted_by_the_host_job_spec_parser_without_git(bare):
    state = _run_path(bare.repo)
    argv = [sys.executable, "-P", "-c", pls._STEP_CODE, "x", "run", "--repo", str(bare.repo), "--state", str(state)]
    spec = host_job.parse_spec([{"name": pls.STEP_NAME, "argv": argv}], repo_root=bare.repo)
    assert spec["steps"][0]["argv"] == argv


# --- the runner alone, without git ----------------------------------------------------


def test_a_command_without_files_passes_in_one_chunk(bare):
    state = _hand_run(bare, [{"name": "whole", "argv": [sys.executable, "fake_suite.py"]}])
    progress = pls.run(bare.repo, state, tree=bare.repo, busy_fn=lambda _root: False)
    assert progress["status"] == "finished"
    last = _last(bare.repo)
    assert last["state"] == "passed"
    assert last["commands"]["whole"]["chunks"] == 1


def test_failed_ids_are_parsed_from_the_chunk_output(bare):
    argv = [sys.executable, "fake_suite.py", "bad.py"]
    state = _hand_run(bare, [{"name": "whole", "argv": argv}])
    pls.run(bare.repo, state, tree=bare.repo, busy_fn=lambda _root: False)
    last = _last(bare.repo)
    assert last["state"] == "failed"
    assert last["commands"]["whole"]["failed_ids"] == ["bad.py::test_x"]
    assert last["commands"]["whole"]["state"] == "failed"


def test_a_nonzero_exit_without_failure_ids_is_failed_never_passed(bare):
    argv = [sys.executable, "fake_suite.py", "--crash"]
    state = _hand_run(bare, [{"name": "whole", "argv": argv}])
    pls.run(bare.repo, state, tree=bare.repo, busy_fn=lambda _root: False)
    entry = _last(bare.repo)["commands"]["whole"]
    assert entry["state"] == "failed"
    assert entry["failed_ids"] == []
    assert entry["reason"] == "chunk_failed_without_ids:rc=3"


def test_a_command_that_cannot_spawn_is_failed(bare):
    state = _hand_run(bare, [{"name": "whole", "argv": [str(bare.repo / "no_such_program_here")]}])
    pls.run(bare.repo, state, tree=bare.repo, busy_fn=lambda _root: False)
    assert _last(bare.repo)["commands"]["whole"]["state"] == "failed"


def test_a_busy_repository_yields_before_any_chunk_and_a_rerun_finishes(bare):
    state = _hand_run(bare, [{"name": "whole", "argv": [sys.executable, "fake_suite.py"]}])
    yielded = pls.run(bare.repo, state, tree=bare.repo, busy_fn=lambda _root: True)
    assert yielded["status"] == "yielded"
    assert not (pls.run_dir(bare.repo) / pls.PROGRESS_LINES_FILE).exists()
    assert not (pls.run_dir(bare.repo) / pls.LAST_FILE).exists()
    finished = pls.run(bare.repo, state, tree=bare.repo, busy_fn=lambda _root: False)
    assert finished["status"] == "finished"
    lines = (pls.run_dir(bare.repo) / pls.PROGRESS_LINES_FILE).read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1
    # a repeated finish writes no second record and keeps no previous one
    pls.run(bare.repo, state, tree=bare.repo, busy_fn=lambda _root: False)
    assert not (pls.run_dir(bare.repo) / pls.PREVIOUS_FILE).exists()


# --- start ----------------------------------------------------------------------------


def test_an_idle_repository_starts_one_job_on_head(env):
    env.configure()
    result = pls.tick(env.repo)
    head = _git(env.repo, "rev-parse", "HEAD")
    assert result["state"] == "started"
    (start,) = env.jobs.starts
    assert start["commit"] == head
    (step,) = start["steps"]
    assert step["argv"][4:6] == [str(Path(pls.__file__).resolve().parents[1]), "run"]
    run_rec = json.loads(_run_path(env.repo).read_text(encoding="utf-8"))
    assert run_rec["commit"] == head
    assert run_rec["tree_id"] == _git(env.repo, "rev-parse", "HEAD^{tree}")
    assert run_rec["job_id"] == result["job_id"]


def test_the_step_argv_is_accepted_by_the_host_job_spec_parser(env):
    env.configure()
    pls.tick(env.repo)
    run_rec = json.loads(_run_path(env.repo).read_text(encoding="utf-8"))
    spec = host_job.parse_spec([pls._step(run_rec)], repo_root=env.repo)
    assert spec["steps"][0]["argv"] == run_rec["step_argv"]


def test_the_step_finds_the_package_without_an_installed_one(env):
    """NF-2026-03305: in a hosted project no interpreter has the hub's package installed."""
    env.configure()
    pls.tick(env.repo)
    argv = json.loads(_run_path(env.repo).read_text(encoding="utf-8"))["step_argv"]
    bare_env = {k: v for k, v in os.environ.items() if k.upper() != "PYTHONPATH"}
    done = subprocess.run(  # -S: no site-packages, so no editable install either
        [argv[0], "-S", *argv[1:]], cwd=env.repo, env=bare_env, capture_output=True, text=True
    )
    assert (done.returncode, done.stderr) == (0, "")
    assert json.loads(done.stdout) == {"status": "yielded"}  # the real idleness check, no task store


def test_the_suite_does_not_see_the_environment_of_the_mcp_server(bare, monkeypatch):
    """NF-2026-03305: the server's repository binding made hundreds of green tests fail."""
    own = str(Path(pls.__file__).resolve().parents[1])
    code = (
        "import os; print([n for n in os.environ if n.upper().startswith('AIWORKHUB_')],"
        " os.environ.get('PYTHONPATH')); raise SystemExit(7)"
    )
    state = _hand_run(bare, [{"name": "whole", "argv": [sys.executable, "-c", code]}])
    monkeypatch.setattr(pls, "busy", lambda _root: False)
    monkeypatch.chdir(bare.repo)
    server = {"AIWORKHUB_REPO_ROOT": "x", "AIWORKHUB_MCP_STDIO_BACKEND": "stdlib",
              "PYTHONPATH": os.pathsep.join([own, "kept"])}
    with mock.patch.dict(os.environ, server):
        assert pls.main(["run", "--repo", str(bare.repo), "--state", str(state)]) == 0
    log = pls.run_dir(bare.repo) / pls.LOG_DIR / "whole-0.log"
    assert log.read_text(encoding="utf-8").strip() == "[] kept"


def test_a_busy_repository_starts_nothing(env):
    env.configure()
    env.idle["why"] = "card_processing"
    assert pls.tick(env.repo) == {"state": "busy", "reason": "card_processing"}
    assert env.jobs.starts == []


def test_unknown_idleness_is_busy_not_idle(env, monkeypatch):
    env.configure()
    monkeypatch.undo()  # the real busy_reason on a repository without a task store
    monkeypatch.setattr(host_job, "start", env.jobs.start)
    result = pls.tick(env.repo)
    assert result["state"] == "busy"
    assert env.jobs.starts == []


def test_a_head_commit_younger_than_settle_seconds_waits(env):
    env.configure(settle_seconds=3600)
    assert pls.tick(env.repo)["state"] == "settling"
    assert env.jobs.starts == []
    assert pls.tick(env.repo, now=time.time() + 7200)["state"] == "started"


def test_two_concurrent_ticks_start_one_run(env):
    env.configure()
    env.jobs.start_delay = 0.3
    barrier = threading.Barrier(4)
    results: list[dict] = []

    def _go() -> None:
        barrier.wait()
        results.append(pls.tick(env.repo))

    threads = [threading.Thread(target=_go) for _ in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert sorted(r["state"] for r in results).count("started") == 1
    assert len(env.jobs.starts) == 1
    assert pls.tick(env.repo)["state"] == "active"
    assert len(env.jobs.starts) == 1


def test_a_tick_never_raises_into_the_scan(env, monkeypatch):
    env.configure()

    def _boom(*_a, **_k):
        raise RuntimeError("boom")

    monkeypatch.setattr(pls, "_maybe_start", _boom)
    result = pls.tick(env.repo)
    assert result["state"] == "error"
    assert "RuntimeError" in result["reason"]
    monkeypatch.setattr(pls, "tick", _boom)
    assert task_reconciler._scan_post_land_suite(SimpleNamespace(repo=env.repo))["state"] == "error"


def test_the_reconciler_phase_is_off_for_a_repository_without_config(tmp_path):
    assert task_reconciler._scan_post_land_suite(SimpleNamespace(repo=tmp_path))["state"] == "off"


# --- the finished run and its record --------------------------------------------------


def test_a_finished_run_records_passed_and_the_same_tree_never_runs_twice(env):
    env.configure()
    started = pls.tick(env.repo)
    finished = _finish_run(env)
    assert finished["state"] == "finished"
    assert env.jobs.discarded == [started["job_id"]]
    assert not _run_path(env.repo).exists()
    last = _last(env.repo)
    assert last["state"] == "passed"
    assert last["commit"] == _git(env.repo, "rev-parse", "HEAD")
    assert last["commands"]["suite"]["state"] == "passed"
    assert last["commands"]["suite"]["failed_ids"] == []
    assert pls.tick(env.repo)["state"] == "idle"
    assert len(env.jobs.starts) == 1


def test_failed_ids_are_recorded_per_command(env):
    env.configure(
        [
            {"name": "suite", "argv": [sys.executable, "fake_suite.py"], "files": ["tests/*.py"]},
            {"name": "other", "argv": [sys.executable, "fake_suite.py"], "files": ["tests/test_a.py"]},
        ],
        chunk_files=1,
    )
    pls.tick(env.repo)
    _finish_run(env)
    last = _last(env.repo)
    assert last["state"] == "failed"
    assert last["commands"]["suite"]["state"] == "failed"
    assert last["commands"]["suite"]["failed_ids"] == ["tests/test_bad.py::test_x"]
    assert last["commands"]["other"]["state"] == "passed"
    lines = (pls.run_dir(env.repo) / pls.PROGRESS_LINES_FILE).read_text(encoding="utf-8").splitlines()
    assert len(lines) == 4
    bad = [json.loads(line) for line in lines if "test_bad" in line]
    assert bad[0]["returncode"] == 1 and bad[0]["failed_ids"] == ["tests/test_bad.py::test_x"]


def test_a_chunk_that_dies_without_failure_ids_is_failed_with_its_files(env):
    env.configure(
        [{"name": "suite", "argv": [sys.executable, "fake_suite.py", "--crash"], "files": ["tests/test_[ab].py"]}],
        chunk_files=2,
    )
    pls.tick(env.repo)
    _finish_run(env)
    entry = _last(env.repo)["commands"]["suite"]
    assert entry["state"] == "failed"
    assert entry["failed_ids"] == []
    assert entry["files"] == ["tests/test_a.py", "tests/test_b.py"]


def test_an_empty_file_match_is_unavailable_never_passed(env):
    env.configure([{"name": "suite", "argv": [sys.executable, "fake_suite.py"], "files": ["nothing/*.py"]}])
    pls.tick(env.repo)
    _finish_run(env)
    last = _last(env.repo)
    assert last["commands"]["suite"]["state"] == "unavailable"
    assert last["commands"]["suite"]["reason"] == "no_files_matched"
    assert last["state"] == "unavailable"


def test_a_command_without_files_is_one_chunk(env):
    env.configure([{"name": "whole", "argv": [sys.executable, "fake_suite.py"]}])
    pls.tick(env.repo)
    _finish_run(env)
    entry = _last(env.repo)["commands"]["whole"]
    assert entry["state"] == "passed"
    assert entry["chunks"] == 1


def test_the_new_failures_seam_is_called_after_a_finished_run_with_failed_ids(env):
    env.configure([{"name": "suite", "argv": [sys.executable, "fake_suite.py"], "files": ["tests/*.py"]}])
    pls.tick(env.repo)
    calls: list[tuple] = []
    _execute(env.repo, on_new_failures=lambda *args: calls.append(args))
    ((root, previous, record),) = calls
    assert Path(root) == env.repo.resolve()
    assert previous is None
    assert record["commands"]["suite"]["failed_ids"] == ["tests/test_bad.py::test_x"]


def test_a_newly_red_test_is_bisected_and_an_already_red_one_is_not(env, monkeypatch):
    from aiworkhub import post_land_bisect

    argv = [sys.executable, "fake_suite.py"]
    env.configure([{"name": "suite", "argv": argv, "files": ["tests/*.py"]}])
    calls: list[tuple] = []
    trees: list[tuple] = []

    def attribute(root, *, good_commit, bad_commit, failed_ids, run_ids):
        calls.append((good_commit, bad_commit, failed_ids))
        run_ids(good_commit, failed_ids)
        return {"guilty": ["x"]}

    monkeypatch.setattr(post_land_bisect, "attribute", attribute)
    monkeypatch.setattr(post_land_bisect, "run_ids_in_tree", lambda *args: trees.append(args) or {})
    pls.tick(env.repo)
    _execute(env.repo, on_new_failures=pls._name_guilty)
    assert calls == [], "the first run has no commit to compare with"
    good = _last(env.repo)["commit"]

    (pls.run_dir(env.repo) / pls.RUN_FILE).unlink()
    (pls.run_dir(env.repo) / pls.PROGRESS_FILE).unlink()
    _commit(env.repo, "tests/test_bad_too.py")
    pls.tick(env.repo)
    _execute(env.repo, on_new_failures=pls._name_guilty)

    last = _last(env.repo)
    assert calls == [(good, last["commit"], ["tests/test_bad_too.py::test_x"])]
    ((_root, commit, ids, prefix, _timeout),) = trees
    assert (commit, ids, prefix) == (good, ["tests/test_bad_too.py::test_x"], argv)
    assert last["bisect"] == {"suite": {"guilty": ["x"]}}


def test_the_job_step_names_the_guilty_commit(env, monkeypatch):
    seen: dict = {}
    # The job step strips the environment of its own process; here that is the suite's.
    monkeypatch.setattr(os, "environ", dict(os.environ))
    monkeypatch.setattr(pls, "run", lambda *args, **kwargs: seen.update(kwargs) or {"status": "finished"})
    assert pls.main(["run", "--repo", str(env.repo), "--state", str(_run_path(env.repo))]) == 0
    assert seen == {"on_new_failures": pls._name_guilty}


# --- yield and resume -----------------------------------------------------------------


def test_a_run_yields_between_chunks_and_resumes_with_only_the_unfinished_files(env):
    env.configure(chunk_files=1)
    pls.tick(env.repo)
    calls = {"n": 0}

    def _busy_after_first(_root) -> bool:
        calls["n"] += 1
        return calls["n"] > 1

    progress = _execute(env.repo, busy_fn=_busy_after_first)
    assert progress["status"] == "yielded"
    lines_file = pls.run_dir(env.repo) / pls.PROGRESS_LINES_FILE
    assert len(lines_file.read_text(encoding="utf-8").splitlines()) == 1
    assert not (pls.run_dir(env.repo) / pls.LAST_FILE).exists()

    # The job ended (yielded); a busy repository is not resumed, an idle one is.
    env.jobs.state = "completed"
    env.idle["why"] = "accept_in_flight"
    assert pls.tick(env.repo)["state"] == "yielded"
    assert len(env.jobs.starts) == 1
    env.idle["why"] = None
    resumed = pls.tick(env.repo)
    assert resumed["state"] == "resumed"
    assert env.jobs.starts[-1]["resume_job_id"] == resumed["job_id"]
    assert env.jobs.starts[-1]["resume_from"] == pls.STEP_NAME

    assert _execute(env.repo)["status"] == "finished"
    run_files = [json.loads(line)["files"] for line in lines_file.read_text(encoding="utf-8").splitlines()]
    assert run_files == [["tests/test_a.py"], ["tests/test_b.py"]]
    assert _last(env.repo)["state"] == "passed"


def test_a_run_whose_process_died_is_resumed_not_restarted(env):
    env.configure()
    started = pls.tick(env.repo)
    env.jobs.state = "lost"
    result = pls.tick(env.repo)
    assert result["state"] == "resumed" and result["job_id"] == started["job_id"]
    assert len(env.jobs.starts) == 2
    assert env.jobs.starts[1]["resume_job_id"] == started["job_id"]
    assert json.loads(_run_path(env.repo).read_text(encoding="utf-8"))["attempts"] == 2


def test_a_missing_tree_restarts_on_the_same_pinned_commit(env):
    env.configure()
    pls.tick(env.repo)
    pinned = _git(env.repo, "rev-parse", "HEAD")
    _commit(env.repo, "later.txt")
    env.jobs.state = "lost"
    env.jobs.missing_tree = True
    result = pls.tick(env.repo)
    assert result["state"] == "resumed" and result["fresh_tree"] is True
    assert env.jobs.starts[-1]["commit"] == pinned


def test_a_run_that_keeps_dying_ends_unavailable_not_passed(env):
    env.configure()
    pls.tick(env.repo)
    run_rec = json.loads(_run_path(env.repo).read_text(encoding="utf-8"))
    run_rec["attempts"] = pls.MAX_ATTEMPTS
    _run_path(env.repo).write_text(json.dumps(run_rec), encoding="utf-8")
    env.jobs.state = "lost"
    assert pls.tick(env.repo)["state"] == "finished"
    entry = _last(env.repo)["commands"]["suite"]
    assert entry["state"] == "unavailable" and entry["reason"] == "run_attempts_exhausted"


def test_yields_never_use_up_the_attempts_but_a_death_does(env):
    env.configure(chunk_files=1)
    pls.tick(env.repo)

    def _attempts() -> int:
        return json.loads(_run_path(env.repo).read_text(encoding="utf-8"))["attempts"]

    env.jobs.state = "completed"
    for _ in range(pls.MAX_ATTEMPTS + 1):
        assert _execute(env.repo, busy_fn=lambda _root: True)["status"] == "yielded"
        assert pls.tick(env.repo)["state"] == "resumed"
    assert _attempts() == 1

    # The resumed runner died before it wrote anything: the old yield does not excuse it.
    env.jobs.state = "lost"
    assert pls.tick(env.repo)["state"] == "resumed"
    assert _attempts() == 2


def test_a_tracked_file_named_like_an_option_stays_a_path(monkeypatch, tmp_path):
    monkeypatch.setattr(pls, "_git_text", lambda *_args: "b.py\0--pdb.py\0a.txt\0")
    assert pls._tracked_files(tmp_path, ["*.py"]) == ["./--pdb.py", "b.py"]


def test_a_run_keeps_its_pinned_commit_and_the_next_names_the_previous(env):
    env.configure()
    first = _git(env.repo, "rev-parse", "HEAD")
    pls.tick(env.repo)
    _commit(env.repo, "later.txt")  # HEAD moves while the run is active
    second = _git(env.repo, "rev-parse", "HEAD")
    assert pls.tick(env.repo)["state"] == "active"
    assert json.loads(_run_path(env.repo).read_text(encoding="utf-8"))["commit"] == first
    assert _finish_run(env)["state"] == "finished"
    assert _last(env.repo)["commit"] == first

    env.jobs.state = "running"
    assert pls.tick(env.repo)["state"] == "started"
    assert env.jobs.starts[-1]["commit"] == second
    assert json.loads(_run_path(env.repo).read_text(encoding="utf-8"))["previous_commit"] == first
    _finish_run(env)
    last = _last(env.repo)
    assert last["commit"] == second
    assert last["previous_commit"] == first
    previous = json.loads((pls.run_dir(env.repo) / pls.PREVIOUS_FILE).read_text(encoding="utf-8"))
    assert previous["commit"] == first
