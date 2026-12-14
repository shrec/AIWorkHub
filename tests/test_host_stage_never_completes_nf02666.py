"""NF-2026-02666: a host stage outlives the process that started it.

``accept_step`` ran the stage on a daemon thread inside the MCP server process
that answered the accept. When that process exited (a turn-scoped manager, a
client reconnect, an editor reload) the thread died with it, no ``result.json``
was written, and every later accept restarted the stage the same way:
``host_validation_pending`` forever. The stage now runs in a detached child
that owns the running marker, and a dead marker without a result counts as one
failed attempt; after a bounded number accept refuses by name.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import uuid
from pathlib import Path
from types import SimpleNamespace

_SRC = Path(__file__).resolve().parents[1] / "src"
_TESTS = Path(__file__).resolve().parent
for _path in (_SRC, _TESTS):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

from aiworkhub import auto_accept_lane, platform_io  # noqa: E402
from aiworkhub import host_validation_stage as hvs  # noqa: E402
from test_host_validation_stage_nf02240 import (  # noqa: E402
    ALLOWED,
    CARD,
    EVIDENCE,
    REQUEST,
    TASK,
    _alive,
    _poll,
    _setup,
    _workspace,
)

# A pid no test process holds; ``process_is_alive`` is patched to call it dead.
DEAD_PID = 2_000_000_123
STAGE_TIMEOUT_SECONDS = 120.0

_HEADER = "import sys\nsys.path[:0] = [{src!r}, {tests!r}]\n"

# The accepting process: answers one accept, prints it and exits at once.
_ACCEPT_BODY = """
import json
import os
from pathlib import Path

from aiworkhub import host_validation_stage as hvs
from aiworkhub.worker_workspace import WorkerWorkspace
from test_host_validation_stage_nf02240 import ALLOWED, CARD, EVIDENCE, REQUEST, TASK

root, child, fixture, db = Path(sys.argv[1]), sys.argv[2], sys.argv[3], Path(sys.argv[4])
hvs.hub_resource_queue.default_db_path = lambda _root: db
hvs._stage_child_argv = lambda launch, _log: [
    sys.executable, child, fixture, "--run-stage", str(launch)
]
(root / "candidate").mkdir(parents=True, exist_ok=True)
workspace = WorkerWorkspace(
    request_id=REQUEST,
    repo=root,
    path=root / "candidate",
    home=root / "home",
    allowed_writes=tuple(ALLOWED),
    parent_baseline={},
    workspace_baseline={},
    base_oid="b" * 40,
)
refusal = hvs.accept_step(root, CARD, REQUEST, TASK, workspace, EVIDENCE)
print(json.dumps({"pid": os.getpid(), "refusal": refusal}))
"""

# The detached stage child: the real child entrypoint over the fake trees.
_CHILD_BODY = """
import traceback
from pathlib import Path

# Its stdio is DEVNULL: a breadcrumb beside the launch file names any early failure.
crumb = Path(sys.argv[3]).with_name("child_breadcrumb.txt")
crumb.write_text("started\\n", encoding="utf-8")
try:
    from aiworkhub import host_validation_stage as hvs
    from test_host_validation_stage_nf02240 import ALLOWED, _alive, _setup

    Path(sys.argv[1]).mkdir(parents=True, exist_ok=True)
    candidate_root, _tree, _bases, runner, ops, db = _setup(Path(sys.argv[1]))
except BaseException:
    crumb.write_text(traceback.format_exc(), encoding="utf-8")
    raise
real = hvs.run_host_stage


def stage(**kwargs):
    kwargs.update(
        tree_ops=ops,
        runner=runner,
        python="python",
        db_path=db,
        candidate_root=candidate_root,
        allowed_writes=ALLOWED,
        cpu_capacity=8,
        resource_kwargs={"is_alive": _alive, "poll_seconds": 0.01},
    )
    return real(**kwargs)


hvs.run_host_stage = stage
hvs.hub_resource_queue.default_db_path = lambda _root: db
raise SystemExit(hvs.stage_child_main(sys.argv[2:]))
"""


def _script(path: Path, body: str) -> Path:
    path.write_text(_HEADER.format(src=str(_SRC), tests=str(_TESTS)) + body, encoding="utf-8")
    return path


def _settled(directory: Path) -> bool:
    return (directory / hvs.RESULT_FILE).exists() and not (directory / hvs.RUNNING_FILE).exists()


def _child_logs(directory: Path) -> str:
    return "\n".join(
        path.read_text(encoding="utf-8", errors="replace")[-2000:]
        for path in sorted(directory.glob(f"{hvs.CHILD_LOG_PREFIX}*"))
    )


def _diagnostics(directory: Path, accept_stderr: str) -> str:
    listing = sorted(path.name for path in directory.iterdir()) if directory.is_dir() else None
    crumb = directory / "child_breadcrumb.txt"
    return json.dumps(
        {
            "stage_dir": listing,
            "marker": hvs._read_json(directory / hvs.RUNNING_FILE),
            "breadcrumb": crumb.read_text(encoding="utf-8")[-2000:] if crumb.exists() else None,
            "child_logs": _child_logs(directory),
            "accept_stderr": accept_stderr[-2000:],
        },
        indent=1,
        default=str,
    )


def _wait_children_exit(directory: Path) -> None:
    """Never leave the detached stage running: wait for every logged child pid."""
    pids = [int(pid) for pid in re.findall(r"host_stage_child pid=(\d+)", _child_logs(directory))]
    assert pids, _child_logs(directory)
    for pid in pids:
        assert _poll(lambda pid=pid: not platform_io.process_is_alive(pid), STAGE_TIMEOUT_SECONDS)


def _in_process_stage(monkeypatch, root: Path):
    candidate_root, _tree, _bases, runner, ops, db = _setup(root)
    real = hvs.run_host_stage

    def stage(**kwargs):
        kwargs.update(
            tree_ops=ops,
            runner=runner,
            python="python",
            db_path=db,
            candidate_root=candidate_root,
            allowed_writes=ALLOWED,
            cpu_capacity=8,
            resource_kwargs={"is_alive": _alive, "poll_seconds": 0.01},
        )
        return real(**kwargs)

    monkeypatch.setattr(hvs, "run_host_stage", stage)
    monkeypatch.setattr(hvs, "workspace_tree_ops", lambda *_a, **_kw: ops)
    monkeypatch.setattr(hvs.hub_resource_queue, "default_db_path", lambda _root: db)
    return candidate_root


def test_explicit_host_commands_reach_a_final_result_and_accept_continues(tmp_path, monkeypatch):
    # The hypothesis: explicit host_commands take no other path than env-skip
    # routes. In a process that stays alive the stage finishes and accept continues.
    assert CARD.get("host_commands") and hvs.card_requests_host_stage(CARD)
    workspace = _workspace(tmp_path, _in_process_stage(monkeypatch, tmp_path))
    assert hvs.accept_step(tmp_path, CARD, REQUEST, TASK, workspace, EVIDENCE) == hvs.PENDING_REFUSAL
    directory = hvs.stage_dir(tmp_path, REQUEST)
    assert _poll(lambda: _settled(directory))
    assert hvs.read_result(tmp_path, REQUEST)["state"] == "passed"
    assert hvs.accept_step(tmp_path, CARD, REQUEST, TASK, workspace, EVIDENCE) == ""
    assert not (directory / hvs.ATTEMPTS_FILE).exists()


def test_a_stage_started_by_a_process_that_exits_still_writes_result_json(tmp_path, monkeypatch):
    fixture = tmp_path / "fixture"
    db = fixture / "runtime" / "task_queue.sqlite"
    accept = _script(tmp_path / "accept_then_exit.py", _ACCEPT_BODY)
    child = _script(tmp_path / "stage_child.py", _CHILD_BODY)
    done = subprocess.run(
        [sys.executable, str(accept), str(tmp_path), str(child), str(fixture), str(db)],
        capture_output=True,
        text=True,
        timeout=STAGE_TIMEOUT_SECONDS,
        cwd=tmp_path,
        check=False,
    )
    assert done.returncode == 0, done.stderr[-2000:]
    reply = json.loads(done.stdout.strip().splitlines()[-1])
    assert reply["refusal"] == hvs.PENDING_REFUSAL
    directory = hvs.stage_dir(tmp_path, REQUEST)
    # The accepting process is gone: a marker still present belongs to the child.
    marker = hvs._read_json(directory / hvs.RUNNING_FILE)
    if marker is not None:
        assert marker.get("pid") != reply["pid"]
    assert _poll(lambda: _settled(directory), STAGE_TIMEOUT_SECONDS), _diagnostics(
        directory, done.stderr
    )
    _wait_children_exit(directory)
    result = hvs.read_result(tmp_path, REQUEST)
    assert result["state"] == "passed", (result, _child_logs(directory))
    monkeypatch.setattr(hvs.hub_resource_queue, "default_db_path", lambda _root: db)
    workspace = _workspace(tmp_path, fixture / "candidate")
    assert hvs.accept_step(tmp_path, CARD, REQUEST, TASK, workspace, EVIDENCE) == ""


def test_repeated_dead_marker_restarts_end_in_a_named_refusal(tmp_path, monkeypatch):
    monkeypatch.setattr(
        hvs.hub_resource_queue, "default_db_path", lambda _root: tmp_path / "runtime.sqlite"
    )
    real_alive = platform_io.process_is_alive
    monkeypatch.setattr(
        platform_io, "process_is_alive", lambda pid: pid != DEAD_PID and real_alive(pid)
    )
    candidate_root = tmp_path / "candidate"
    candidate_root.mkdir()
    workspace = _workspace(tmp_path, candidate_root)
    starts: list[str] = []

    def dies(directory, _request_id, token, _stage_kwargs, _launch=None):
        # What an exiting host process leaves behind: its marker, no result.
        starts.append(token)
        hvs._write_json(
            directory / hvs.RUNNING_FILE, {"pid": DEAD_PID, "token": token, "started_at": "x"}
        )
        hvs.stage_child_log(directory, token).write_text(
            f"Traceback (most recent call last):\nMemoryError: boom{len(starts)}\n",
            encoding="utf-8",
        )

    monkeypatch.setattr(hvs, "_start_background", dies)
    for _ in range(hvs.MAX_STAGE_ATTEMPTS):
        assert hvs.accept_step(tmp_path, CARD, REQUEST, TASK, workspace, EVIDENCE) == (
            hvs.PENDING_REFUSAL
        )
    assert len(starts) == hvs.MAX_STAGE_ATTEMPTS

    refusal = hvs.accept_step(tmp_path, CARD, REQUEST, TASK, workspace, EVIDENCE)
    prefix = f"{hvs.NEVER_COMPLETED_REFUSAL}:attempts={hvs.MAX_STAGE_ATTEMPTS}"
    assert refusal.startswith(prefix), refusal
    assert f"boom{hvs.MAX_STAGE_ATTEMPTS}" in refusal and len(refusal) <= 200
    # It stays the same named refusal and starts nothing more.
    assert hvs.accept_step(tmp_path, CARD, REQUEST, TASK, workspace, EVIDENCE) == refusal
    assert len(starts) == hvs.MAX_STAGE_ATTEMPTS
    directory = hvs.stage_dir(tmp_path, REQUEST)
    record = json.loads((directory / hvs.ATTEMPTS_FILE).read_text(encoding="utf-8"))
    assert [row["token"] for row in record["attempts"]] == starts
    assert not (directory / hvs.RESULT_FILE).exists()


def test_the_named_refusal_is_not_retried_as_pending() -> None:
    calls: list[int] = []
    refusal = f"{hvs.NEVER_COMPLETED_REFUSAL}:attempts={hvs.MAX_STAGE_ATTEMPTS}:boom"

    def accept(*_args, **_kwargs):
        calls.append(1)
        return {"ok": False, "error": refusal}

    def sleep(_seconds: float) -> None:
        raise AssertionError("a named refusal is never waited out")

    outcome = auto_accept_lane.run_attempt(
        object(), repo=".", task_id="T", request_id="R",
        packet_fn=lambda *_a, **_k: _packet(), accept_fn=accept,
        sleep_fn=sleep, clock_fn=lambda: 0.0,
    )
    assert outcome["state"] == auto_accept_lane.STATE_FAILED
    assert outcome["reasons"] == [f"accept_refused:{refusal}"]
    assert calls == [1]


def _packet():
    from test_auto_accept_lane_nf02103 import _packet as packet

    return packet()


def _dead_marker_env(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setattr(
        hvs.hub_resource_queue, "default_db_path", lambda _root: tmp_path / "runtime.sqlite"
    )
    real_alive = platform_io.process_is_alive
    monkeypatch.setattr(
        platform_io, "process_is_alive", lambda pid: pid != DEAD_PID and real_alive(pid)
    )


def _dead_marker(directory: Path, token: str) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    hvs._write_json(
        directory / hvs.RUNNING_FILE, {"pid": DEAD_PID, "token": token, "started_at": "x"}
    )


def _launch_file(directory: Path, token: str, request_id: str, root: Path) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / hvs.LAUNCH_FILE
    hvs._write_json(
        path,
        {
            "schema_id": hvs.LAUNCH_SCHEMA_ID,
            "token": token,
            "repo_root": str(root),
            "request_id": request_id,
            "task_id": TASK,
        },
    )
    return path


def test_an_import_failure_of_the_child_reaches_the_log_and_the_refusal(tmp_path, monkeypatch):
    # Review fix 1: fd 2 points at the log before any aiworkhub import, so a
    # child that cannot even import the stage module still explains itself.
    _dead_marker_env(monkeypatch, tmp_path)
    broken = tmp_path / "broken_root"
    (broken / "aiworkhub").mkdir(parents=True)
    (broken / "aiworkhub" / "__init__.py").write_text("", encoding="utf-8")
    candidate_root = tmp_path / "candidate"
    candidate_root.mkdir()
    workspace = _workspace(tmp_path, candidate_root)
    codes: list[int] = []

    def dies_at_import(directory, _request_id, token, _stage_kwargs, _launch=None):
        # The launcher has exited (dead pid); its child failed before any adopt.
        _dead_marker(directory, token)
        log = hvs.stage_child_log(directory, token)
        argv = hvs._stage_child_argv(directory / hvs.LAUNCH_FILE, log)
        argv[argv.index(str(log)) - 1] = str(broken)
        done = subprocess.run(
            argv,
            cwd=directory,
            env=hvs._stage_child_env(),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=STAGE_TIMEOUT_SECONDS,
            check=False,
        )
        codes.append(done.returncode)
        assert "ModuleNotFoundError" in log.read_text(encoding="utf-8", errors="replace")

    monkeypatch.setattr(hvs, "_start_background", dies_at_import)
    for _ in range(hvs.MAX_STAGE_ATTEMPTS):
        assert hvs.accept_step(tmp_path, CARD, REQUEST, TASK, workspace, EVIDENCE) == (
            hvs.PENDING_REFUSAL
        )
    assert len(codes) == hvs.MAX_STAGE_ATTEMPTS and all(code != 0 for code in codes)
    refusal = hvs.accept_step(tmp_path, CARD, REQUEST, TASK, workspace, EVIDENCE)
    assert refusal.startswith(f"{hvs.NEVER_COMPLETED_REFUSAL}:attempts="), refusal
    assert "ModuleNotFoundError" in refusal and "last_stderr=none" not in refusal, refusal


def test_the_child_runs_with_safe_path_and_without_pythonpath(tmp_path, monkeypatch):
    # Review fix 2: neither the cwd nor PYTHONPATH can shadow the stdlib in the child.
    from aiworkhub import process_launcher_launch_isolated as isolated

    argv = hvs._stage_child_argv(tmp_path / "launch.json", tmp_path / "child.log")
    assert "-P" in argv and argv.index("-P") < argv.index("-c")
    assert argv[argv.index("-c") + 1].startswith("import os, sys; fd = os.open(sys.argv[2]")
    monkeypatch.setenv("PYTHONPATH", str(tmp_path / "shadow"))
    monkeypatch.setenv("AIWORKHUB_NF02666_KEPT", "1")
    seen: dict = {}

    def spawn(_popen, spawned_argv, **kwargs):
        seen.update(kwargs, argv=spawned_argv)
        return SimpleNamespace(pid=os.getpid())

    monkeypatch.setattr(isolated, "spawn_with_stdin_payload", spawn)
    directory = tmp_path / "stage"
    directory.mkdir()
    token = uuid.uuid4().hex
    hvs._start_detached(directory, token, {"request_id": REQUEST})
    assert "PYTHONPATH" not in seen["env"]
    assert seen["env"].get("AIWORKHUB_NF02666_KEPT") == "1"
    assert seen["argv"][:3] == [sys.executable, "-P", "-c"]
    assert str(hvs.stage_child_log(directory, token)) in seen["argv"]
    # The production argv imports the real tree under -P without PYTHONPATH.
    log = tmp_path / "real_child.log"
    done = subprocess.run(
        hvs._stage_child_argv(tmp_path / "missing_launch.json", log),
        cwd=tmp_path,
        env=hvs._stage_child_env(),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        timeout=STAGE_TIMEOUT_SECONDS,
        check=False,
    )
    text = log.read_text(encoding="utf-8", errors="replace")
    assert done.returncode == 2 and "Traceback" not in text, (done.returncode, text[-2000:])


def test_a_launch_routed_to_another_stage_dir_is_refused(tmp_path):
    # Review fix 3: a launch file only runs the stage of the directory it sits in.
    directory = hvs.stage_dir(tmp_path, REQUEST)
    other = REQUEST[:-1] + ("1" if REQUEST[-1] == "0" else "0")
    assert hvs.stage_dir(tmp_path, other) != directory
    for root, request_id in ((tmp_path, other), (tmp_path / "elsewhere", REQUEST)):
        token = uuid.uuid4().hex
        _dead_marker(directory, token)
        launch = _launch_file(directory, token, request_id, root)
        assert hvs.stage_child_main(["--run-stage", str(launch)]) == 2
        marker = hvs._read_json(directory / hvs.RUNNING_FILE)
        assert marker["pid"] == DEAD_PID and "adopted_at" not in marker
        log = hvs.stage_child_log(directory, token).read_text(encoding="utf-8")
        assert "host_stage_child launch_route_mismatch" in log


def test_a_token_that_is_not_a_claimed_uuid_never_names_a_path(tmp_path):
    # Review fix 4: the token is a path component; only uuid4().hex may name the log.
    directory = tmp_path / "stage"
    for token in ("/../../x", "..\\..\\x", "", "A" * 32, "0" * 31, "0" * 33):
        path = hvs.stage_child_log(directory, token)
        assert path.parent == directory, token
        assert path.name == f"{hvs.CHILD_LOG_PREFIX}unknown.log", token
    good = uuid.uuid4().hex
    assert hvs.stage_child_log(directory, good).name == f"{hvs.CHILD_LOG_PREFIX}{good}.log"
    real = hvs.stage_dir(tmp_path, REQUEST)
    _dead_marker(real, "../../escaped")
    launch = _launch_file(real, "../../escaped", REQUEST, tmp_path)
    assert hvs.stage_child_main(["--run-stage", str(launch)]) == 2
    assert not list(tmp_path.rglob(f"{hvs.CHILD_LOG_PREFIX}*"))
    assert hvs._read_json(real / hvs.RUNNING_FILE)["pid"] == DEAD_PID
