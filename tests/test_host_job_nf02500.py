"""NF-2026-02500: host jobs -- ordered argv steps with decide/on_fail/resume/cancel and one receipt."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

_SRC = Path(__file__).resolve().parents[1] / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from aiworkhub import host_job, hub_resource_queue, mcp_tool_metadata, platform_io  # noqa: E402

PY = sys.executable

# The toy job's one script: every invocation bumps its own counter in counts.json.
JOB_SCRIPT = """import json
import pathlib
import sys
import time

name = sys.argv[1]
counts_path = pathlib.Path("counts.json")
counts = json.loads(counts_path.read_text()) if counts_path.exists() else {}
counts[name] = counts.get(name, 0) + 1
counts_path.write_text(json.dumps(counts))
print("ran", name, counts[name])
if name == "build":
    pathlib.Path("built.txt").write_text(pathlib.Path("version.txt").read_text())
elif name == "measure":
    verdict = "NOT_KEPT" if counts[name] == 1 else "KEPT"
    pathlib.Path("measure.json").write_text(json.dumps({"verdict": verdict}))
elif name == "fail":
    print("build broke")
    sys.exit(3)
elif name == "sleep":
    pathlib.Path("sleeping.txt").write_text("1")
    time.sleep(120)
elif name == "hold":
    deadline = time.monotonic() + 60
    while not pathlib.Path("release.flag").exists() and time.monotonic() < deadline:
        time.sleep(0.05)
elif name == "artifact":
    pathlib.Path("out").mkdir(exist_ok=True)
    pathlib.Path("out/result.txt").write_text("artifact")
    pathlib.Path("secret.txt").write_text("nope")
"""


def _git(cwd: Path, *args: str) -> str:
    """Git in ``cwd`` with a fixed identity and the hub's own git environment."""
    from aiworkhub import worker_workspace

    done = subprocess.run(
        [
            "git", "-c", "user.email=t@t", "-c", "user.name=t", "-c", "commit.gpgsign=false",
            "-c", "core.autocrlf=false", *args,
        ],
        cwd=str(cwd),
        env=worker_workspace._git_environment(),
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        check=False,
    )
    assert done.returncode == 0, (args, done.returncode, done.stderr[-2000:])
    return done.stdout.strip()


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    root.mkdir()
    _git(root, "init")
    _git(root, "config", "core.autocrlf", "false")
    (root / ".gitignore").write_text(".aiworkhub/\n", encoding="utf-8")
    (root / "job.py").write_text(JOB_SCRIPT, encoding="utf-8")
    (root / "version.txt").write_text("v1\n", encoding="utf-8")
    _git(root, "add", ".")
    _git(root, "commit", "-m", "init")
    return root


@pytest.fixture
def db(tmp_path: Path) -> Path:
    return tmp_path / "hub.db"


def _run(name: str, **extra) -> dict:
    return {"name": name, "kind": "run", "argv": [PY, "job.py", name], **extra}


def _toy_steps() -> list[dict]:
    return [
        _run("build"),
        _run("measure"),
        {
            "name": "decide",
            "kind": "decide",
            "file": "measure.json",
            "path": "verdict",
            "map": {"NOT_KEPT": "rollback", "KEPT": host_job.END},
        },
        _run("rollback"),
    ]


def _start(repo: Path, db: Path, steps: list[dict], **kwargs) -> dict:
    reply = host_job.start(repo, steps, db_path=db, resource_wait_seconds=30, spawn=False, **kwargs)
    assert reply["ok"] is True and reply["state"] == host_job.STATE_QUEUED
    return reply


def _counts(reply: dict) -> dict:
    return json.loads((Path(reply["tree"]) / "counts.json").read_text())


def test_toy_build_measure_decide_rollback_writes_one_receipt(repo: Path, db: Path) -> None:
    reply = _start(repo, db, _toy_steps())
    record = host_job.run_job(reply["record_path"])

    assert record["state"] == host_job.STATE_COMPLETED
    assert record["verdict"] == "NOT_KEPT"
    assert [row["name"] for row in record["rows"]] == ["build", "measure", "decide", "rollback"]
    decide = record["rows"][2]
    assert decide["value"] == "NOT_KEPT" and decide["next"] == "rollback"
    assert _counts(reply) == {"build": 1, "measure": 1, "rollback": 1}
    receipt_files = list(host_job.job_dir(repo, reply["job_id"]).glob("receipt*.json"))
    assert [path.name for path in receipt_files] == ["receipt.json"]
    receipt = json.loads(receipt_files[0].read_text(encoding="utf-8"))
    assert receipt["schema_id"] == host_job.RECEIPT_SCHEMA_ID and receipt["job_id"] == reply["job_id"]
    assert receipt["pinned_commit"] == reply["pinned_commit"]
    for step in receipt["steps"]:
        assert step["rc"] == 0 and step["wall_seconds"] >= 0
        assert step["started_at"] and step["finished_at"]
    run_rows = [step for step in receipt["steps"] if step["kind"] == "run"]
    for step in run_rows:
        assert f"ran {step['name']} 1" in step["log_tail"] and step["log_head"]
    assert "counts.json" in receipt["changed_files"] and "built.txt" in receipt["changed_files"]
    assert record["callback_result"]["state"] == "not_requested"
    # The canonical tree never ran anything.
    assert not (repo / "counts.json").exists() and not (repo / "built.txt").exists()
    assert Path(reply["tree"]).resolve().is_relative_to(
        (repo / ".aiworkhub" / "runtime" / "worktrees").resolve()
    )


def test_resume_from_measure_reruns_measure_and_decide_in_the_same_tree(repo: Path, db: Path) -> None:
    reply = _start(repo, db, _toy_steps())
    host_job.run_job(reply["record_path"])

    resumed = host_job.start(repo, resume_job_id=reply["job_id"], resume_from="measure", spawn=False)
    assert resumed["ok"] is True and resumed["tree"] == reply["tree"] and resumed["attempt"] == 2
    record = host_job.run_job(resumed["record_path"])

    assert record["state"] == host_job.STATE_COMPLETED and record["verdict"] == "KEPT"
    # build and rollback ran once; measure and decide ran again, in the same tree.
    assert _counts(reply) == {"build": 1, "measure": 2, "rollback": 1}
    second = [row["name"] for row in record["rows"] if row["attempt"] == 2]
    assert second == ["measure", "decide"]
    assert sum(1 for row in record["rows"] if row["name"] == "decide") == 2
    assert (Path(reply["tree"]) / "built.txt").read_text() == "v1\n"
    assert [p.name for p in host_job.job_dir(repo, reply["job_id"]).glob("receipt*.json")] == [
        "receipt.json"
    ]
    receipt = json.loads(host_job.receipt_path(repo, reply["job_id"]).read_text(encoding="utf-8"))
    assert receipt["attempts"] == 2 and receipt["verdict"] == "KEPT"


def test_failing_build_runs_on_fail(repo: Path, db: Path) -> None:
    steps = [_run("build", argv=[PY, "job.py", "fail"]), _run("measure"), _run("cleanup")]
    reply = _start(repo, db, steps, on_fail="cleanup")
    record = host_job.run_job(reply["record_path"])

    assert record["state"] == host_job.STATE_FAILED and record["failed_step"] == "build"
    assert [(row["name"], row["role"], row["rc"]) for row in record["rows"]] == [
        ("build", "step", 3),
        ("cleanup", "on_fail", 0),
    ]
    assert "build broke" in record["rows"][0]["log_tail"]
    assert _counts(reply) == {"fail": 1, "cleanup": 1}


def test_on_fail_step_is_never_reached_by_default_order(repo: Path, db: Path) -> None:
    reply = _start(repo, db, [_run("build"), _run("cleanup"), _run("measure")], on_fail="cleanup")
    record = host_job.run_job(reply["record_path"])
    assert record["state"] == host_job.STATE_COMPLETED
    assert [row["name"] for row in record["rows"]] == ["build", "measure"]


def test_on_fail_step_is_never_the_start_step(repo: Path, db: Path) -> None:
    reply = _start(repo, db, [_run("rollback"), _run("build")], on_fail="rollback")
    record = host_job.run_job(reply["record_path"])
    assert record["state"] == host_job.STATE_COMPLETED
    assert [row["name"] for row in record["rows"]] == ["build"]
    with pytest.raises(host_job.HostJobError) as caught:
        host_job.parse_spec([_run("rollback")], on_fail="rollback")
    assert caught.value.reason == "host_job_on_fail_is_the_only_step"


def test_no_step_ever_runs_with_a_shell(repo: Path, db: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    reply = _start(repo, db, _toy_steps())
    calls: list[tuple[object, dict]] = []
    real = subprocess.Popen

    def spy(args, *rest, **kwargs):
        calls.append((args, dict(kwargs)))
        return real(args, *rest, **kwargs)

    monkeypatch.setattr(host_job.subprocess, "Popen", spy)
    record = host_job.run_job(reply["record_path"])
    assert record["state"] == host_job.STATE_COMPLETED
    step_calls = [args for args, _ in calls if isinstance(args, list) and "job.py" in args]
    assert len(step_calls) == 3  # build, measure, rollback
    for args, kwargs in calls:
        assert isinstance(args, list), args
        assert kwargs.get("shell", False) is False, args


@pytest.mark.parametrize(
    ("argv", "reasons"),
    [
        ("python job.py build", {"host_job_argv_not_a_list"}),
        ([PY, "job.py", "a`b"], {"host_job_argv_refused"}),
        ([PY, "job.py", "|", "x"], {"host_job_argv_not_shell_free", "host_job_argv_refused"}),
        # cmd.exe would re-parse a batch file's argument, quoted or not.
        (["build.CMD", "a|b"], {"host_job_argv_refused"}),
        (["tools/run.bat", "print(1) > x"], {"host_job_argv_refused"}),
        # The parser strips (or refuses) an env prefix; either way it never runs altered.
        (["FOO=1", PY, "job.py"], {"host_job_argv_not_shell_free", "host_job_argv_refused"}),
        ([], {"host_job_argv_size_invalid"}),
    ],
)
def test_shell_shaped_argv_is_refused(argv, reasons: set) -> None:
    with pytest.raises(host_job.HostJobError) as caught:
        host_job.parse_spec([{"name": "bad", "argv": argv}])
    assert caught.value.reason in reasons


def test_operator_characters_inside_a_native_argument_are_kept() -> None:
    argv = [PY, "-c", "print(1 | 2 > 0); pass"]
    assert host_job.validate_argv(argv) == argv


def test_pinned_commit_tree_is_used_even_if_head_moves(repo: Path, db: Path) -> None:
    pinned = _git(repo, "rev-parse", "HEAD")
    reply = _start(repo, db, [_run("build")])
    assert reply["pinned_commit"] == pinned
    (repo / "version.txt").write_text("v2\n", encoding="utf-8")
    _git(repo, "commit", "-q", "-am", "move head")
    assert _git(repo, "rev-parse", "HEAD") != pinned

    record = host_job.run_job(reply["record_path"])
    assert record["state"] == host_job.STATE_COMPLETED
    assert (Path(reply["tree"]) / "built.txt").read_text() == "v1\n"
    assert _git(Path(reply["tree"]), "rev-parse", "HEAD") == pinned


def test_job_holds_the_cpu_heavy_lease_while_a_step_runs(repo: Path, db: Path) -> None:
    reply = _start(repo, db, [_run("hold")])
    owner = f"host_job:{reply['job_id']}"
    done: dict = {}
    worker = threading.Thread(target=lambda: done.update(host_job.run_job(reply["record_path"])))
    worker.start()
    try:
        holder = None
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            view = hub_resource_queue.status(db, hub_resource_queue.CPU_HEAVY)["resources"][0]
            record = host_job.status(repo, reply["job_id"])
            holder = view["holder"]
            if holder and (record.get("current_step") or {}).get("name") == "hold":
                break
            time.sleep(0.05)
        assert holder is not None and holder["owner"] == owner
        assert host_job.status(repo, reply["job_id"])["state"] == host_job.STATE_RUNNING
    finally:
        (Path(reply["tree"]) / "release.flag").write_text("go")
        worker.join(60)
    assert done["state"] == host_job.STATE_COMPLETED
    assert done["lease"]["owner"] == owner
    assert hub_resource_queue.status(db, hub_resource_queue.CPU_HEAVY)["resources"][0]["holder"] is None


def test_cancel_kills_the_sleeping_step_tree_and_keeps_the_record(repo: Path, db: Path) -> None:
    reply = host_job.start(
        repo, [_run("sleep"), _run("after")], db_path=db, resource_wait_seconds=30, spawn=True
    )
    job_id, tree = reply["job_id"], Path(reply["tree"])
    step_pid = None
    deadline = time.monotonic() + 90
    while time.monotonic() < deadline:
        record = host_job.status(repo, job_id)
        current = record.get("current_step") or {}
        if current.get("name") == "sleep" and (tree / "sleeping.txt").exists():
            step_pid = current["pid"]
            break
        assert record["state"] not in host_job.TERMINAL_STATES, record
        time.sleep(0.1)
    assert step_pid is not None, "the sleep step never started"

    cancelled = host_job.cancel(repo, job_id)
    assert cancelled["ok"] is True and cancelled["state"] == host_job.STATE_CANCELLED
    assert cancelled["cancelled_step"] == "sleep"
    gone = time.monotonic() + 20
    while platform_io.process_is_alive(step_pid) and time.monotonic() < gone:
        time.sleep(0.1)
    assert not platform_io.process_is_alive(step_pid)
    time.sleep(1.0)
    assert "after" not in _counts(reply)
    assert host_job.record_path(repo, job_id).is_file()
    assert host_job.receipt_path(repo, job_id).is_file()
    assert host_job.status(repo, job_id)["state"] == host_job.STATE_CANCELLED
    assert hub_resource_queue.status(db, hub_resource_queue.CPU_HEAVY)["resources"][0]["holder"] is None
    with pytest.raises(host_job.HostJobError) as again:
        host_job.cancel(repo, job_id)
    assert again.value.reason == "host_job_already_terminal"


def test_finished_job_emits_one_callback_with_job_id_and_verdict(
    repo: Path, db: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from aiworkhub import callback_store

    seen: list[tuple] = []

    def fake_enqueue(conn, task_id, thread, transition, **kwargs):
        seen.append((task_id, thread, transition, kwargs))
        return True

    monkeypatch.setattr(callback_store, "enqueue_callback", fake_enqueue)
    callback = {"task_id": "NF-2026-02500", "provider": "claude", "thread_id": "thread-1"}
    reply = _start(repo, db, _toy_steps(), callback=callback)
    record = host_job.run_job(reply["record_path"])

    assert len(seen) == 1
    task_id, thread, transition, kwargs = seen[0]
    assert (task_id, thread, transition) == ("NF-2026-02500", "thread-1", "review_ready")
    assert kwargs["request_id"] == reply["job_id"] and kwargs["provider"] == "claude"
    assert reply["job_id"] in kwargs["event_id"] and kwargs["event_id"].endswith(":NOT_KEPT")
    assert record["callback_result"]["state"] == "emitted"
    assert record["callback_result"]["verdict"] == "NOT_KEPT"


def test_unmapped_decide_value_fails_closed(repo: Path, db: Path) -> None:
    steps = _toy_steps()
    steps[2]["map"] = {"KEPT": host_job.END}
    reply = _start(repo, db, steps)
    record = host_job.run_job(reply["record_path"])
    assert record["state"] == host_job.STATE_FAILED and record["failed_step"] == "decide"
    assert record["rows"][-1]["error"].startswith("host_job_decide_value_unmapped:decide:NOT_KEPT")


def test_promote_copies_only_inside_allowed_paths(repo: Path, db: Path) -> None:
    good = [
        _run("artifact"),
        {"name": "promote", "kind": "promote", "paths": ["out/result.txt"]},
    ]
    reply = _start(repo, db, good, promote_allowed=["out/*"])
    record = host_job.run_job(reply["record_path"])
    assert record["state"] == host_job.STATE_COMPLETED
    assert (repo / "out" / "result.txt").read_text() == "artifact"

    bad = [_run("artifact"), {"name": "promote", "kind": "promote", "paths": ["secret.txt"]}]
    reply = _start(repo, db, bad, promote_allowed=["out/*"])
    record = host_job.run_job(reply["record_path"])
    assert record["state"] == host_job.STATE_FAILED
    assert record["rows"][-1]["error"].startswith("host_job_promote_outside_allowed:secret.txt")
    assert not (repo / "secret.txt").exists()
    with pytest.raises(host_job.HostJobError) as caught:
        host_job.parse_spec(bad)
    assert caught.value.reason == "host_job_promote_allowed_missing"


def test_spec_refusals_name_their_cause() -> None:
    cases = [
        ([], "host_job_steps_missing"),
        ([_run("a"), _run("a")], "host_job_step_name_duplicate"),
        ([{"name": "a", "kind": "shell", "argv": [PY]}], "host_job_step_kind_unknown"),
        ([{"name": "a", "kind": ["run"], "argv": [PY]}], "host_job_step_kind_unknown"),
        ([_run("a", next="nowhere")], "host_job_step_target_unknown"),
        ([_run("a", cwd="../out")], "host_job_cwd_outside_tree"),
    ]
    for steps, reason in cases:
        with pytest.raises(host_job.HostJobError) as caught:
            host_job.parse_spec(steps)
        assert caught.value.reason == reason, steps


def test_manager_tools_are_registered_as_manager_rows() -> None:
    from aiworkhub import server

    for name in (
        "aiworkhub_manager_host_job_start",
        "aiworkhub_manager_host_job_status",
        "aiworkhub_manager_host_job_cancel",
    ):
        assert callable(getattr(server, name)), name
        assert dict(mcp_tool_metadata.MCP_TOOL_PROFILES[name]) == dict(
            mcp_tool_metadata.MCP_TOOL_PROFILES["aiworkhub_manager_resource_status"]
        ), name


# --- the step engine without git ---------------------------------------------------
# The tests above build a real repository. These substitute ONLY the three git
# touch points (commit resolution, tree creation, changed-file listing) so the
# step loop, resume, the detached child, the lease and cancel are exercised even
# where git itself cannot run; nothing else is stubbed.


@pytest.fixture
def plain_repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    import shutil

    root = tmp_path / "p"  # short: a step cwd must stay under Windows MAX_PATH
    root.mkdir()
    (root / "job.py").write_text(JOB_SCRIPT, encoding="utf-8")
    (root / "version.txt").write_text("v1\n", encoding="utf-8")

    def fake_tree(repo_root: Path, job_id: str, oid: str) -> Path:
        path, home = host_job._tree_paths(repo_root, job_id)
        path.mkdir(parents=True)
        home.mkdir()
        for name in ("job.py", "version.txt"):
            shutil.copy2(repo_root / name, path / name)
        return path

    monkeypatch.setattr(host_job, "resolve_commit", lambda repo_root, commit: "0" * 40)
    monkeypatch.setattr(host_job, "_create_tree", fake_tree)
    monkeypatch.setattr(host_job, "_changed_files", lambda tree: [])
    return root


def test_engine_toy(plain_repo: Path, db: Path) -> None:
    """Toy job, resume from measure and on_fail, without git (short name: MAX_PATH)."""
    reply = _start(plain_repo, db, _toy_steps())
    record = host_job.run_job(reply["record_path"])
    assert record["state"] == host_job.STATE_COMPLETED, (
        record.get("error"),
        [(row["name"], row.get("rc"), row.get("error"), row.get("spawn_error"), row.get("log_tail"))
         for row in record.get("rows") or []],
    )
    assert record["verdict"] == "NOT_KEPT"
    assert [row["name"] for row in record["rows"]] == ["build", "measure", "decide", "rollback"]
    assert all(row["rc"] == 0 and row["wall_seconds"] >= 0 for row in record["rows"])
    receipt = json.loads(host_job.receipt_path(plain_repo, reply["job_id"]).read_text(encoding="utf-8"))
    assert [step["name"] for step in receipt["steps"]] == ["build", "measure", "decide", "rollback"]
    assert "ran rollback 1" in receipt["steps"][-1]["log_tail"]
    assert record["lease"]["owner"] == f"host_job:{reply['job_id']}"

    # A previous attempt's terminal fields (here: a stale cancel) must not leak into the resume.
    stale_keys = ("cancelled_at", "cancelled_step", "cancelled_pids", "cancelled_pids_skipped",
                  "changed_files_error", "pid_start_ticks")
    stale = host_job._load_path(Path(reply["record_path"]))
    stale.update({key: "stale" for key in stale_keys})
    host_job._write(Path(reply["record_path"]), stale)
    resumed = host_job.start(plain_repo, resume_job_id=reply["job_id"], resume_from="measure", spawn=False)
    assert resumed["tree"] == reply["tree"]
    fresh = host_job._load_path(Path(resumed["record_path"]))
    assert [key for key in stale_keys if key in fresh] == []
    record = host_job.run_job(resumed["record_path"])
    assert record["state"] == host_job.STATE_COMPLETED and record["verdict"] == "KEPT"
    assert _counts(reply) == {"build": 1, "measure": 2, "rollback": 1}
    assert [row["name"] for row in record["rows"] if row["attempt"] == 2] == ["measure", "decide"]

    failing = [_run("build", argv=[PY, "job.py", "fail"]), _run("measure"), _run("cleanup")]
    reply = _start(plain_repo, db, failing, on_fail="cleanup")
    record = host_job.run_job(reply["record_path"])
    assert record["state"] == host_job.STATE_FAILED and record["failed_step"] == "build"
    assert [(row["name"], row["rc"]) for row in record["rows"]] == [("build", 3), ("cleanup", 0)]


def test_resume_drops_the_dead_launcher_so_a_second_resume_is_refused(
    plain_repo: Path, db: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    reply = _start(plain_repo, db, _toy_steps())
    host_job.run_job(reply["record_path"])
    # A spawned attempt leaves its launcher file behind; by resume time that pid is dead.
    host_job._write(host_job.job_dir(plain_repo, reply["job_id"]) / host_job.LAUNCHER_FILE, {"pid": 4242})
    monkeypatch.setattr(platform_io, "process_is_alive", lambda pid: False)
    host_job.start(plain_repo, resume_job_id=reply["job_id"], resume_from="measure", spawn=False)
    with pytest.raises(host_job.HostJobError) as caught:
        host_job.start(plain_repo, resume_job_id=reply["job_id"], resume_from="measure", spawn=False)
    assert str(caught.value) == f"host_job_still_active:{host_job.STATE_QUEUED}"


def test_callback_without_provider_is_refused_not_dropped(plain_repo: Path, db: Path) -> None:
    with pytest.raises(host_job.HostJobError) as caught:
        _start(plain_repo, db, _toy_steps(), callback={"task_id": "NF-2026-02500", "thread_id": "thread-1"})
    assert caught.value.reason == "host_job_callback_incomplete"


def test_engine_cancel(plain_repo: Path, db: Path) -> None:
    """Detached job holds cpu_heavy, then cancel kills its step tree, without git."""
    reply = host_job.start(
        plain_repo, [_run("sleep"), _run("after")], db_path=db, resource_wait_seconds=30, spawn=True
    )
    job_id, tree = reply["job_id"], Path(reply["tree"])
    step_pid = None
    deadline = time.monotonic() + 90
    while time.monotonic() < deadline:
        record = host_job.status(plain_repo, job_id)
        current = record.get("current_step") or {}
        if current.get("name") == "sleep" and (tree / "sleeping.txt").exists():
            step_pid = current["pid"]
            break
        assert record["state"] not in host_job.TERMINAL_STATES, (
            record.get("error"),
            [(row["name"], row.get("rc"), row.get("error"), row.get("spawn_error"))
             for row in record.get("rows") or []],
        )
        time.sleep(0.1)
    child_log = host_job.job_dir(plain_repo, job_id) / "child.log"
    assert step_pid is not None, child_log.read_text(encoding="utf-8", errors="replace")[-2000:]
    holder = hub_resource_queue.status(db, hub_resource_queue.CPU_HEAVY)["resources"][0]["holder"]
    assert holder is not None and holder["owner"] == f"host_job:{job_id}"

    cancelled = host_job.cancel(plain_repo, job_id)
    assert cancelled["state"] == host_job.STATE_CANCELLED and cancelled["cancelled_step"] == "sleep"
    gone = time.monotonic() + 20
    while platform_io.process_is_alive(step_pid) and time.monotonic() < gone:
        time.sleep(0.1)
    assert not platform_io.process_is_alive(step_pid)
    time.sleep(1.0)
    assert _counts(reply) == {"sleep": 1}
    assert host_job.status(plain_repo, job_id)["state"] == host_job.STATE_CANCELLED
    assert host_job.receipt_path(plain_repo, job_id).is_file()
    assert hub_resource_queue.status(db, hub_resource_queue.CPU_HEAVY)["resources"][0]["holder"] is None


# --- review rework: commit argv, step targets, PID fencing, cancel race, promote links ---


@pytest.mark.parametrize("commit", [" --output=x", "-x", "   "])
def test_commit_option_shaped_after_strip_is_refused_before_git(
    tmp_path: Path, commit: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    def no_git(*_args, **_kwargs):
        raise AssertionError("git must not run for a refused commit")

    monkeypatch.setattr(host_job, "_git", no_git)
    with pytest.raises(host_job.HostJobError) as caught:
        host_job.resolve_commit(tmp_path, commit)
    assert caught.value.reason == "host_job_commit_invalid"


def test_commit_revision_follows_end_of_options(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[list[str]] = []

    def fake_git(argv, cwd, *, phase):
        seen.append(list(argv))
        return subprocess.CompletedProcess(argv, 0, stdout="a" * 40 + "\n", stderr="")

    monkeypatch.setattr(host_job, "_git", fake_git)
    assert host_job.resolve_commit(tmp_path, "  main  ") == "a" * 40
    argv = seen[0]
    assert argv[argv.index("--end-of-options") + 1] == "main^{commit}"


@pytest.mark.parametrize(
    "step",
    [
        _run("a", next=["b"]),
        {"name": "d", "kind": "decide", "file": "m.json", "path": "v", "map": {"x": {"a": 1}}},
        {"name": "d", "kind": "decide", "file": "m.json", "path": "v", "map": {"x": host_job.END},
         "default": ["a"]},
    ],
)
def test_unhashable_step_target_is_a_named_refusal(step: dict) -> None:
    with pytest.raises(host_job.HostJobError) as caught:
        host_job.parse_spec([step])
    assert caught.value.reason == "host_job_step_invalid"


def _sleeper() -> subprocess.Popen:
    return subprocess.Popen(  # owned by the caller's ``with`` block
        [PY, "-c", "import time; time.sleep(60)"],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )


def test_cancel_never_kills_a_pid_whose_creation_time_differs(
    plain_repo: Path, db: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    reply = _start(plain_repo, db, [_run("sleep")])
    path = Path(reply["record_path"])
    kills: list[int] = []
    monkeypatch.setattr(platform_io, "terminate_process_tree", lambda pid, **_kw: kills.append(pid) or True)
    with _sleeper() as sleeper:
        try:
            ticks = host_job._start_ticks(sleeper.pid)
            assert ticks is not None
            record = host_job._load_path(path)
            record.update(
                state=host_job.STATE_RUNNING,
                pid=sleeper.pid,
                pid_start_ticks=ticks + 1,  # the PID was reused by a different process
                current_step={"name": "sleep", "pid": sleeper.pid, "start_ticks": ticks + 7},
            )
            host_job._write(path, record)
            # A launcher PID reused by a different process: a proven mismatch, not a match.
            host_job._write(
                path.with_name(host_job.LAUNCHER_FILE), {"pid": sleeper.pid, "start_ticks": ticks + 3}
            )
            cancelled = host_job.cancel(plain_repo, reply["job_id"])
            assert sleeper.poll() is None
        finally:
            sleeper.kill()
    assert kills == []
    assert cancelled["state"] == host_job.STATE_CANCELLED and cancelled["cancelled_pids"] == {}
    skipped = cancelled["cancelled_pids_skipped"]
    assert skipped["launcher"].startswith("mismatch:")
    assert skipped["child"].startswith("mismatch:") and skipped["step"].startswith("mismatch:")


def test_cancel_refuses_when_a_process_identity_cannot_be_verified(repo: Path, db: Path) -> None:
    reply = _start(repo, db, [_run("build")])
    job_id = reply["job_id"]
    path = host_job.record_path(repo, job_id)
    record = host_job._load_path(path)
    record.update(state=host_job.STATE_RUNNING, pid=os.getpid(), pid_start_ticks=None)
    host_job._write(path, record)
    with pytest.raises(host_job.HostJobError) as caught:
        host_job.cancel(repo, job_id)
    assert caught.value.reason == "host_job_cancel_unverified"
    assert "child=start_ticks_unknown" in str(caught.value)
    # The process may still run: the record stays running, never cancelled.
    assert host_job.status(repo, job_id)["state"] == host_job.STATE_RUNNING


def test_cancel_returns_a_job_that_finished_during_the_kill_unchanged(
    plain_repo: Path, db: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    reply = _start(plain_repo, db, [_run("sleep")])
    path = Path(reply["record_path"])
    emitted: list[dict] = []
    monkeypatch.setattr(host_job, "_emit_callback", lambda record: emitted.append(record) or {})

    def child_finishes_in_the_window(pid: int, **_kw) -> bool:
        done = host_job._load_path(path)
        done.pop("current_step", None)
        done.update(state=host_job.STATE_COMPLETED, finished_at="by-the-child", verdict="KEPT")
        host_job._write(path, done)
        return True

    monkeypatch.setattr(platform_io, "terminate_process_tree", child_finishes_in_the_window)
    with _sleeper() as sleeper:
        try:
            record = host_job._load_path(path)
            record.update(state=host_job.STATE_RUNNING, pid=sleeper.pid,
                          pid_start_ticks=host_job._start_ticks(sleeper.pid))
            host_job._write(path, record)
            result = host_job.cancel(plain_repo, reply["job_id"])
        finally:
            sleeper.kill()
    assert result["state"] == host_job.STATE_COMPLETED and result["finished_at"] == "by-the-child"
    assert emitted == []
    on_disk = host_job._load_path(path)
    assert on_disk["state"] == host_job.STATE_COMPLETED and on_disk["verdict"] == "KEPT"
    assert "cancelled_at" not in on_disk and "cancelled_pids" not in on_disk
    assert not host_job.receipt_path(plain_repo, reply["job_id"]).exists()


def test_engine_promote_copies_only_inside_allowed_paths(plain_repo: Path, db: Path) -> None:
    """The resolved-destination promote path, without git: copy in, refuse out."""
    good = [_run("artifact"), {"name": "promote", "kind": "promote", "paths": ["out/result.txt"]}]
    record = host_job.run_job(_start(plain_repo, db, good, promote_allowed=["out/*"])["record_path"])
    assert record["state"] == host_job.STATE_COMPLETED, record["rows"][-1].get("error")
    assert record["rows"][-1]["promoted"] == ["out/result.txt"]
    assert (plain_repo / "out" / "result.txt").read_text() == "artifact"

    bad = [_run("artifact"), {"name": "promote", "kind": "promote", "paths": ["secret.txt"]}]
    record = host_job.run_job(_start(plain_repo, db, bad, promote_allowed=["out/*"])["record_path"])
    assert record["state"] == host_job.STATE_FAILED
    assert record["rows"][-1]["error"].startswith("host_job_promote_outside_allowed:secret.txt")
    assert not (plain_repo / "secret.txt").exists()


def test_promote_refuses_a_symlinked_destination_parent(plain_repo: Path, db: Path, tmp_path: Path) -> None:
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    inside = plain_repo / "private"
    inside.mkdir()
    steps = [_run("artifact"), {"name": "promote", "kind": "promote", "paths": ["out/result.txt"]}]
    for target in (elsewhere, inside):
        link = plain_repo / "out"
        try:
            link.symlink_to(target, target_is_directory=True)
        except (OSError, NotImplementedError) as exc:
            pytest.skip(f"symlink creation not permitted: {exc}")
        try:
            reply = _start(plain_repo, db, steps, promote_allowed=["out/*"])
            record = host_job.run_job(reply["record_path"])
        finally:
            link.unlink()
        assert record["state"] == host_job.STATE_FAILED
        assert record["rows"][-1]["error"].startswith(
            "host_job_promote_destination_symlink:out/result.txt"
        )
        assert list(target.iterdir()) == []


# --- NF-2026-02907: a run step may name a stored recipe instead of argv ----------


def _job_recipe(version: str = "1.0.0"):
    from aiworkhub import tool_recipes as tr

    return tr.Recipe(
        id="job-step",
        version=version,
        task_kind=tr.TaskKind.TEST,
        parameters=(tr.ParamSpec("name", tr.ParamType.STR, required=True),),
        argv=(tr.lit("python"), tr.lit("job.py"), tr.slot("name")),
    )


def test_recipe_step_is_pinned_at_start_runs_and_writes_recipe_receipts(repo: Path, db: Path) -> None:
    from aiworkhub import tool_recipes_store as store

    recipe = _job_recipe()
    store.put_recipe(repo, recipe)
    steps = [
        {"name": "build", "recipe": "recipe:job-step name=build"},
        {"name": "measure", "recipe": "job-step", "params": {"name": "measure"}},
    ]

    reply = _start(repo, db, steps)
    record = host_job.run_job(reply["record_path"])

    assert record["state"] == host_job.STATE_COMPLETED, record.get("rows")
    pinned = record["steps"][0]["recipe"]
    assert pinned["digest"] == recipe.digest and pinned["version"] == "1.0.0"
    assert pinned["ref"] == f"recipe:job-step@1.0.0#{recipe.digest} name=build"
    assert pinned["argvs"] == [["python", "job.py", "build"]]
    assert _counts(reply) == {"build": 1, "measure": 1}
    stored = store.list_receipts(repo, recipe_id="job-step")
    assert len(stored) == 2
    assert all(item["exit"]["exit_code"] == 0 for item in stored)
    receipt = json.loads(Path(record["receipt_path"]).read_text(encoding="utf-8"))
    digests = {step["recipe_receipt"]["receipt_digest"] for step in receipt["steps"]}
    assert digests == {item["digest"] for item in stored}
    assert "ran build 1" in receipt["steps"][0]["log_tail"]


def test_recipe_step_refuses_an_unknown_recipe_at_start(repo: Path, db: Path) -> None:
    with pytest.raises(host_job.HostJobError) as refused:
        host_job.start(repo, [{"name": "build", "recipe": "recipe:missing"}], db_path=db, spawn=False)
    assert refused.value.reason == "host_job_recipe_refused"
    with pytest.raises(host_job.HostJobError) as both:
        host_job.parse_spec(
            [{"name": "build", "recipe": "job-step", "argv": [PY, "job.py", "build"]}],
            repo_root=repo,
        )
    assert both.value.reason == "host_job_recipe_and_argv"


def test_recipe_pipeline_step_fails_fast_with_one_combined_receipt(repo: Path, db: Path) -> None:
    from aiworkhub import tool_recipes_store as store

    store.put_recipe(repo, _job_recipe())
    store.put_pipeline(
        repo, "job-chain", "1.0.0",
        [
            {"recipe_id": "job-step", "params": {"name": "build"}},
            {"recipe_id": "job-step", "params": {"name": "fail"}},
            {"recipe_id": "job-step", "params": {"name": "measure"}},
        ],
    )

    reply = _start(repo, db, [{"name": "chain", "recipe": "recipe:job-chain"}])
    record = host_job.run_job(reply["record_path"])

    assert record["state"] == host_job.STATE_FAILED
    row = record["rows"][-1]
    assert row["rc"] == 3 and [step["rc"] for step in row["recipe_steps"]] == [0, 3]
    assert _counts(reply) == {"build": 1, "fail": 1}
    outcome = row["recipe_receipt"]
    assert outcome["status"] == "failed" and outcome["failed_step"] == 1
    assert outcome["skipped_steps"] == 1 and outcome["receipt_persisted"] is True
    combined = store.list_pipeline_receipts(repo, pipeline_id="job-chain")
    assert [item["digest"] for item in combined] == [outcome["receipt_digest"]]
    assert [step["state"] for step in combined[0]["steps"]] == ["ran", "ran", "skipped"]


def test_recipe_step_refuses_digest_drift_after_the_job_was_queued(repo: Path, db: Path) -> None:
    from aiworkhub import tool_recipes_store as store

    store.put_recipe(repo, _job_recipe())
    store.put_pipeline(
        repo, "job-chain", "1.0.0", [{"recipe_id": "job-step", "params": {"name": "build"}}]
    )
    reply = _start(repo, db, [{"name": "chain", "recipe": "recipe:job-chain"}])
    # The unversioned step now resolves to a different manifest: the pin no longer holds.
    store.put_recipe(repo, _job_recipe("2.0.0"))

    record = host_job.run_job(reply["record_path"])

    assert record["state"] == host_job.STATE_FAILED
    assert "recipe_digest_changed" in record["rows"][-1]["error"]
    assert not (Path(reply["tree"]) / "counts.json").exists()


def test_recipe_pipeline_step_executes_fail_fast_without_git(tmp_path: Path) -> None:
    """The step loop's recipe path on a plain directory tree (no git checkout needed)."""
    from aiworkhub import tool_recipes_store as store

    root, tree = tmp_path / "canonical", tmp_path / "tree"
    root.mkdir()
    tree.mkdir()
    (tree / "job.py").write_text(JOB_SCRIPT, encoding="utf-8")
    (tree / "version.txt").write_text("v1\n", encoding="utf-8")
    store.put_recipe(root, _job_recipe())
    store.put_pipeline(
        root, "job-chain", "1.0.0",
        [
            {"recipe_id": "job-step", "params": {"name": "build"}},
            {"recipe_id": "job-step", "params": {"name": "fail"}},
            {"recipe_id": "job-step", "params": {"name": "measure"}},
        ],
    )
    spec = host_job.parse_spec([{"name": "chain", "recipe": "recipe:job-chain"}], repo_root=root)
    step = spec["steps"][0]
    assert "argv" not in step and step["recipe"]["kind"] == "pipeline"
    assert step["recipe"]["argvs"] == [
        ["python", "job.py", "build"], ["python", "job.py", "fail"], ["python", "job.py", "measure"]
    ]
    path = tmp_path / "job" / host_job.RECORD_FILE
    path.parent.mkdir()
    record: dict = {"attempt": 1, "rows": []}

    row = host_job._execute(step, record, path, root, tree, "step")

    assert row["rc"] == 3, (row.get("error"), row.get("log_tail"))
    # ``python`` is the repository's interpreter (here the hub's own), not PATH's.
    assert {item["argv"][0] for item in row["recipe_steps"]} == {sys.executable}
    assert [item["rc"] for item in row["recipe_steps"]] == [0, 3]
    assert json.loads((tree / "counts.json").read_text()) == {"build": 1, "fail": 1}
    assert "build broke" in row["log_tail"]
    outcome = row["recipe_receipt"]
    assert outcome["status"] == "failed" and outcome["failed_step"] == 1
    assert outcome["skipped_steps"] == 1 and outcome["receipt_persisted"] is True
    combined = store.list_pipeline_receipts(root, pipeline_id="job-chain")
    assert [item["digest"] for item in combined] == [outcome["receipt_digest"]]
    assert {item["digest"] for item in store.list_receipts(root, recipe_id="job-step")} == {
        item["receipt_digest"] for item in row["recipe_steps"]
    }

    # Drift after the spec was pinned: the step is refused before anything runs.
    store.put_recipe(root, _job_recipe("2.0.0"))
    refused = host_job._execute(step, record, path, root, tree, "step")
    assert refused["rc"] == 1 and "recipe_digest_changed" in refused["error"]
    assert json.loads((tree / "counts.json").read_text()) == {"build": 1, "fail": 1}

    with pytest.raises(host_job.HostJobError) as unknown:
        host_job.parse_spec([{"name": "x", "recipe": "recipe:missing"}], repo_root=root)
    assert unknown.value.reason == "host_job_recipe_refused"
