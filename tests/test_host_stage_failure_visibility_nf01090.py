"""NF-2026-01090: a failing host-stage step describes itself.

Per-command bounded logs in the stage dir, separate stdout/stderr tails, the
executable and PATH of each row, a failing-step record when the stage fails
before any host command, and the validation-PATH-first system tool resolver.
"""

from __future__ import annotations

import json
import os
import sqlite3
import sys
from pathlib import Path

import pytest

from aiworkhub import host_validation_stage as hvs
from aiworkhub import task_store, toolchain_registry
from aiworkhub import workspace_prepare

REQUEST = "req_nf01090_visibility"
TASK = "TASK_NF01090"
CARD = {"task_id": TASK, "host_commands": [["git", "diff", "--check"]]}


def _alive(_pid: int) -> bool:
    return True


def _env_with_path_first(first: str) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if k.upper() != "PATH"}
    original = next((v for k, v in os.environ.items() if k.upper() == "PATH"), "")
    env["PATH"] = first + os.pathsep + original
    return env


def _db(tmp_path: Path) -> Path:
    db = tmp_path / "runtime" / "task_queue.sqlite"
    db.parent.mkdir(parents=True)
    conn = sqlite3.connect(db)
    try:
        conn.executescript(task_store.SCHEMA)
        conn.commit()
    finally:
        conn.close()
    return db


def _stage(tmp_path: Path, build_candidate, runner=None) -> dict:
    spec = hvs.parse_host_spec(CARD)
    assert spec is not None
    candidate_root = tmp_path / "candidate"
    candidate_root.mkdir()
    return hvs.run_host_stage(
        repo_root=tmp_path,
        request_id=REQUEST,
        task_id=TASK,
        spec=spec,
        tree_ops=hvs.TreeOps(build_candidate=build_candidate, build_base=build_candidate),
        base_oid="b" * 40,
        candidate_root=candidate_root,
        allowed_writes=("src/mod.py",),
        db_path=_db(tmp_path),
        runner=runner,
        python="python",
        cpu_capacity=4,
        resource_kwargs={"is_alive": _alive, "poll_seconds": 0.01},
    )


def _tree(tmp_path: Path) -> hvs.TreeHandle:
    root = tmp_path / "tree"
    root.mkdir()
    return hvs.TreeHandle(path=root, record={}, changed=lambda: [], cleanup=lambda: None)


_FAILING_SCRIPT = (
    "import sys\n"
    "sys.stdout.write('o' * 5000 + 'STDOUT-END')\n"
    "sys.stderr.write('e' * 3000 + 'CMAKE-BOOM')\n"
    "sys.exit(3)\n"
)


def test_run_argv_persists_bounded_logs_and_labels_the_row(tmp_path):
    marker = str(tmp_path / "marker-bin")
    env = _env_with_path_first(marker)
    logs = tmp_path / "stage" / "logs"
    row = hvs.run_argv([sys.executable, "-c", _FAILING_SCRIPT], tmp_path, env=env, log_dir=logs)
    assert row["returncode"] == 3
    assert row["executable"] == sys.executable
    assert row["env_path"] == env["PATH"]
    assert row["env_path"].startswith(marker)
    assert "log_error" not in row
    out_log, err_log = Path(row["stdout_log"]), Path(row["stderr_log"])
    assert out_log.parent == logs and err_log.parent == logs
    assert out_log.read_text() == row["stdout_tail"]
    assert err_log.read_text() == row["stderr_tail"]
    assert out_log.read_text().endswith("STDOUT-END") and len(out_log.read_text()) == 5010
    assert err_log.read_text().endswith("CMAKE-BOOM") and len(err_log.read_text()) == 3010
    # first unused name: a second command never reuses the first one's files
    again = hvs.run_argv([sys.executable, "-c", "print(1)"], tmp_path, env=env, log_dir=logs)
    assert Path(again["stdout_log"]) != out_log and Path(again["stderr_log"]) != err_log
    assert out_log.read_text().endswith("STDOUT-END")


def test_a_log_persist_failure_never_changes_the_verdict(tmp_path):
    blocker = tmp_path / "not-a-dir"
    blocker.write_text("file")
    ok = hvs.run_argv(
        [sys.executable, "-c", "pass"], tmp_path, env=dict(os.environ), log_dir=blocker / "logs"
    )
    bad = hvs.run_argv(
        [sys.executable, "-c", "raise SystemExit(2)"],
        tmp_path,
        env=dict(os.environ),
        log_dir=blocker / "logs",
    )
    assert ok["returncode"] == 0 and bad["returncode"] == 2
    for row in (ok, bad):
        assert row["log_error"] and "stdout_log" not in row


def test_a_spawn_failure_row_still_names_executable_and_path(tmp_path):
    missing = str(tmp_path / "no-such-binary")
    env = {"PATH": str(tmp_path)}
    row = hvs.run_argv([missing], tmp_path, env=env)
    assert row["spawn_error"]
    assert row["executable"] == missing and row["env_path"] == str(tmp_path)


def test_row_summary_keeps_stderr_tail_beside_a_long_stdout():
    limit = hvs.SECTION_TAIL_CHARS
    row = {
        "argv": ["cmake", "-S", "."],
        "returncode": 1,
        "stdout_tail": "o" * (limit * 4) + "OUT-END",
        "stderr_tail": "e" * (limit + 500) + "ERR-END",
        "executable": "/usr/bin/cmake",
        "env_path": "/usr/local/bin:/usr/bin:/bin",
        "stdout_log": "/s/logs/0.stdout",
        "stderr_log": "/s/logs/0.stderr",
    }
    summary = hvs._row_summary(row)
    assert summary["stderr_tail"].endswith("ERR-END") and len(summary["stderr_tail"]) == limit
    assert summary["stdout_tail"].endswith("OUT-END") and len(summary["stdout_tail"]) == limit
    # the concatenated field is kept as it was: its tail is the stderr's end
    assert len(summary["output_tail"]) == limit and summary["output_tail"].endswith("ERR-END")
    for key in ("executable", "env_path", "stdout_log", "stderr_log"):
        assert summary[key] == row[key]


def test_a_failing_host_command_row_is_fully_visible_in_the_section(tmp_path):
    env = _env_with_path_first(str(tmp_path / "marker-bin"))
    logs = tmp_path / ".aiworkhub" / "runtime" / "host_stage" / REQUEST / hvs.LOG_DIR

    def runner(argv, cwd):
        row = hvs.run_argv([sys.executable, "-c", _FAILING_SCRIPT], cwd, env=env, log_dir=logs)
        row["declared_argv"] = list(argv)
        return row

    result = _stage(tmp_path, lambda: _tree(tmp_path), runner)
    assert result["state"] == "failed"
    assert hvs.accept_gate(tmp_path, CARD, REQUEST) == "host_validation_stage_failed"
    section = hvs.review_packet_section(tmp_path, REQUEST, CARD)
    assert section is not None
    (row,) = section["host_commands"]
    assert row["stderr_tail"].endswith("CMAKE-BOOM")
    assert row["stdout_tail"].endswith("STDOUT-END")
    assert "CMAKE-BOOM" not in row["stdout_tail"]
    assert row["executable"] == sys.executable
    assert row["env_path"] == env["PATH"]
    assert Path(row["stdout_log"]).read_text().endswith("STDOUT-END")
    assert len(Path(row["stderr_log"]).read_text()) == 3010
    stored = json.loads(
        (tmp_path / ".aiworkhub" / "runtime" / "host_stage" / REQUEST / hvs.RESULT_FILE).read_text()
    )
    assert stored["host_commands"][0]["stderr_log"] == row["stderr_log"]


def test_a_workspace_prepare_failure_leaves_a_failing_step_record(tmp_path):
    receipt = {
        "status": "failed",
        "returncode": 2,
        "argv0": "cmake",
        "argc": 3,
        "output_tail": "CMake Error: generator Ninja missing\n",
    }

    def build_candidate():
        try:
            raise workspace_prepare.WorkspacePrepareError("failed", "exit=2:boom", receipt)
        except workspace_prepare.WorkspacePrepareError as exc:
            raise hvs.HostStageError("combined_tree_" + str(exc)) from exc

    result = _stage(tmp_path, build_candidate)
    assert result["state"] == "error"
    step = result["failed_step"]
    assert step["step"] == "tree_build"
    assert step["error_code"].startswith("combined_tree_workspace_prepare_failed")
    assert step["returncode"] == 2 and step["argv0"] == "cmake"
    assert "Ninja missing" in step["output_tail"]
    section = hvs.review_packet_section(tmp_path, REQUEST, CARD)
    assert section is not None and section["failed_step"] == step
    # the stable refusal strings are unchanged
    assert hvs.accept_gate(tmp_path, CARD, REQUEST) == "host_validation_stage_error"


def test_a_tree_build_failure_without_a_process_names_step_and_code(tmp_path):
    def build_candidate():
        raise hvs.HostStageError("host_stage_candidate_workspace_prepare_unrecorded")

    result = _stage(tmp_path, build_candidate)
    step = result["failed_step"]
    assert step["step"] == "tree_build"
    assert step["error_code"] == "host_stage_candidate_workspace_prepare_unrecorded"
    assert "returncode" not in step
    section = hvs.review_packet_section(tmp_path, REQUEST, CARD)
    assert section is not None and section["failed_step"]["step"] == "tree_build"


def test_a_passing_stage_has_no_failing_step_record(tmp_path):
    def runner(argv, cwd):
        return {"argv": list(argv), "returncode": 0, "timed_out": False, "stdout_tail": "ok"}

    result = _stage(tmp_path, lambda: _tree(tmp_path), runner)
    assert result["state"] == "passed"
    assert "failed_step" not in result


# ------------------------------------------------------------ resolver PATH policy

posix_only = pytest.mark.skipif(
    os.name == "nt", reason="POSIX PATH policy: Windows resolution is unchanged"
)


def _fake_tool(directory: Path, name: str) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / name
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o755)
    with os.fdopen(fd, "w") as handle:
        handle.write("#!/bin/sh\nexit 0\n")
    return path


@pytest.fixture
def two_paths(tmp_path, monkeypatch):
    lane, ambient = tmp_path / "lane-bin", tmp_path / "ambient-bin"
    monkeypatch.setattr(toolchain_registry, "VALIDATION_POSIX_PATH", str(lane))
    monkeypatch.setenv("PATH", str(ambient))
    monkeypatch.setattr(toolchain_registry, "registered_toolchain", lambda name: None)
    monkeypatch.setattr(
        toolchain_registry,
        "SYSTEM_VALIDATION_EXECUTABLES",
        frozenset({"cmake", "node", "npm", "npx", "onlyambient"}),
    )
    return lane, ambient


@posix_only
def test_the_validation_path_binary_wins_over_the_ambient_one(two_paths):
    lane, ambient = two_paths
    wanted = _fake_tool(lane, "cmake")
    _fake_tool(ambient, "cmake")
    resolved = toolchain_registry._resolve_trusted_system_validation_executable("cmake")
    assert resolved == wanted.resolve()


@posix_only
def test_the_ambient_path_is_the_fallback_when_the_lane_has_no_such_tool(two_paths):
    _lane, ambient = two_paths
    only = _fake_tool(ambient, "onlyambient")
    resolved = toolchain_registry._resolve_trusted_system_validation_executable("onlyambient")
    assert resolved == only.resolve()


@posix_only
@pytest.mark.parametrize("name", ["node", "npm", "npx"])
def test_node_family_keeps_the_ambient_first_lookup(two_paths, name):
    lane, ambient = two_paths
    _fake_tool(lane, name)
    wanted = _fake_tool(ambient, name)
    resolved = toolchain_registry._resolve_trusted_system_validation_executable(name)
    assert resolved == wanted.resolve()


@posix_only
def test_the_lane_path_constant_is_the_path_the_validation_lane_runs_with(tmp_path):
    from aiworkhub import worker_workspace

    env = worker_workspace.sanitized_env("validation", home=tmp_path / "home")
    assert toolchain_registry.VALIDATION_POSIX_PATH == env["PATH"]
