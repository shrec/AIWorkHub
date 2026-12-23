"""Portable fresh-install lifecycle qualification used by release CI.

No paid model is launched.  The test exercises the installed Python package,
real stdio MCP discovery, InitRepo, first multi-language Source Graph index,
repo-local context persistence, exact task claim, terminal review, callback,
manager acceptance, reload recovery and same-id two-repository isolation.
"""

from __future__ import annotations

import json
import os
import queue
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

import aiworkhub
from aiworkhub import (
    callback_store,
    context_writes,
    core,
    platform_io,
    process_launcher,
    repository_bootstrap,
    source_graph,
    source_graph_daemon,
    source_graph_writer,
    task_engine,
    task_store,
)


THREAD_ID = "019f5097-6dbe-7172-870a-945afc5f3bfa"
RUNNER = "qualification_worker"
TOPIC = "release_qualification"
TASK_ID = "AIWORKHUB_FRESH_INSTALL_QUALIFICATION"


def _manager_identity() -> dict[str, str]:
    return {
        "provider": "codex",
        "session_id": THREAD_ID,
        "thread_id": THREAD_ID,
        "window_id": "qualification_window",
    }


def _bind(monkeypatch, repo: Path) -> None:
    monkeypatch.setenv("AIWORKHUB_REPO_ROOT", str(repo))
    monkeypatch.delenv("AIWORKHUB_REPO", raising=False)
    monkeypatch.setenv("AIWORKHUB_ALLOW_WRITES", "1")
    monkeypatch.setattr(core, "_PROCESS_REPO_ROOT_OVERRIDE", None)


def _create() -> dict:
    result = core.create_task(
        TASK_ID,
        "Fresh-install qualification",
        RUNNER,
        TOPIC,
        "Exercise the portable lifecycle without launching a paid model.",
            ["terminal review and callback are durable"],
            ["qualification-evidence.json"],
            required_outputs=["qualification-evidence.json"],
            validation=["python -c \"print('qualification')\""],
            custom_template_escape="audited_custom_unclassified",
    )
    assert result["ok"] is True, result
    return json.loads(result["stdout"])


def _stdio_tool_names(repo: Path, children: list[int]) -> set[str]:
    env = dict(os.environ)
    env["AIWORKHUB_REPO_ROOT"] = str(repo)
    env["AIWORKHUB_REPO"] = str(repo)
    package_root = str(Path(aiworkhub.__file__).resolve().parent.parent)
    env["PYTHONPATH"] = os.pathsep.join(
        value for value in (package_root, env.get("PYTHONPATH", "")) if value
    )
    process = subprocess.Popen(
        [sys.executable, "-m", "aiworkhub.server"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=env,
        bufsize=1,
    )
    # The server bootstraps repo's Source Graph daemon at startup, so it is a writer too.
    children.append(process.pid)
    assert process.stdin is not None
    assert process.stdout is not None
    assert process.stderr is not None
    responses: queue.Queue[dict | BaseException] = queue.Queue()

    def _read_stdout() -> None:
        try:
            for line in process.stdout:
                if line.strip():
                    responses.put(json.loads(line))
        except BaseException as exc:  # pragma: no cover - diagnostic transport path
            responses.put(exc)

    reader = threading.Thread(target=_read_stdout, daemon=True)
    reader.start()

    def _write(message: dict) -> None:
        process.stdin.write(json.dumps(message) + "\n")
        process.stdin.flush()

    def _wait_for(response_id: int, timeout: float = 30.0) -> dict:
        deadline = time.monotonic() + timeout
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                stderr = process.stderr.read()[-2000:] if process.poll() is not None else ""
                raise AssertionError(
                    f"stdio MCP response id={response_id} timed out; "
                    f"returncode={process.poll()}; stderr={stderr}"
                )
            try:
                message = responses.get(timeout=remaining)
            except queue.Empty as exc:
                raise AssertionError(f"stdio MCP response id={response_id} timed out") from exc
            if isinstance(message, BaseException):
                raise AssertionError(f"stdio MCP reader failed: {message!r}") from message
            if message.get("id") == response_id:
                return message

    try:
        _write({
            "jsonrpc": "2.0", "id": 1, "method": "initialize",
            "params": {
                "protocolVersion": "2024-11-05",
                "capabilities": {},
                "clientInfo": {"name": "release-qualification", "version": "1"},
            },
        })
        initialized = _wait_for(1)
        assert "result" in initialized, initialized
        _write({"jsonrpc": "2.0", "method": "notifications/initialized", "params": {}})
        _write({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}})
        response = _wait_for(2)
        return {tool["name"] for tool in response["result"]["tools"]}
    finally:
        process.stdin.close()
        try:
            process.wait(timeout=10)
        except subprocess.TimeoutExpired:
            process.terminate()
            process.wait(timeout=10)


# NF-2026-01097: how long a writer the teardown stopped may take to be gone, the daemon
# stop's own bound: a build the stdio MCP child started may still be finishing its write.
WRITER_EXIT_SECONDS = source_graph_daemon._STOP_DAEMON_WAIT_SECONDS


def _writer_pids(repo: Path) -> set[int]:
    """The pids ``repo``'s durable records name as its Source Graph writers.

    Its writer owner (owner.json) and its retained build child, when either is recorded.
    """

    owner = source_graph_writer.describe_owner(repo).get("pid")
    build = (source_graph_daemon._read_build_identity(repo) or {}).get("pid")
    return {
        pid
        for pid in (owner, build)
        if isinstance(pid, int) and not isinstance(pid, bool) and pid > 0
    }


class _SourceGraphWriters:
    """The repositories a test gives Source Graph writers, and the MCP children it runs."""

    def __init__(self) -> None:
        self.repos: list[Path] = []
        self.children: list[int] = []

    def stop(self) -> None:
        """Stop every writer, then prove that none survives (NF-2026-01097).

        The 0.13.24 and 0.13.25 release cuts sat at 99% for 20+ min: this test never
        stopped repo_b's InitRepo daemon, which kept rewriting repo_b's source_graph.sqlite
        in its xdist worker 20 min after the test ended and held the cut's stall guard
        open. This process's own daemons are stopped and must release the writer owner
        record; every other recorded writer, the stdio MCP child and any build child, must
        be gone. Liveness is platform_io's, which never signals the pid: on Windows
        os.kill(pid, 0) terminates it.
        """

        recorded = set(self.children)
        for repo in self.repos:
            recorded |= _writer_pids(repo)
            source_graph_daemon.stop_daemon(repo)
        for repo in self.repos:
            assert source_graph_daemon.get_daemon(repo) is None, f"{repo.name} kept a daemon"
            recorded |= _writer_pids(repo)
        deadline = time.monotonic() + WRITER_EXIT_SECONDS
        alive = {pid for pid in recorded - {os.getpid()} if platform_io.process_is_alive(pid)}
        while alive and time.monotonic() < deadline:
            time.sleep(0.1)
            alive = {pid for pid in alive if platform_io.process_is_alive(pid)}
        assert not alive, f"Source Graph / MCP writer pid(s) alive after teardown: {sorted(alive)}"
        # This process is alive by definition; stopping its daemons released its ownership.
        for repo in self.repos:
            owner = source_graph_writer.describe_owner(repo)
            pid = owner.get("pid")
            assert pid is None or not platform_io.process_is_alive(pid), (repo.name, owner)


@pytest.fixture
def source_graph_writers():
    """Every Source Graph / MCP writer the test starts, stopped in teardown, pass or fail."""

    writers = _SourceGraphWriters()
    yield writers
    writers.stop()


def _build_progress_signature(daemon) -> tuple:
    health = daemon.health()
    return (
        health.get("status"),
        health.get("last_run_at"),
        health.get("last_error"),
        (health.get("recovery") or {}).get("phase"),
        health.get("files_seen"),
        health.get("refresh_job_id"),
    )


def _wait_for_first_build_progressing(
    daemon, *, quiet_seconds: float = 10.0, slice_seconds: float = 1.0
) -> bool:
    """Wait for the first build while the daemon keeps making progress (NF-2026-02609).

    An absolute 10 s bound measured validation-lane load as much as the build.
    The wait ends True when the build completes; False when the daemon thread
    is gone without completing, or when its published state (status, last run,
    error, recovery phase, files seen, refresh job) has not changed for
    ``quiet_seconds`` scaled by the host-load factor.  Every observed change
    restarts that quiet window.
    """

    from conftest import wall_clock_scale

    quiet = quiet_seconds * wall_clock_scale()
    last = _build_progress_signature(daemon)
    quiet_since = time.monotonic()
    while True:
        if daemon.wait_for_first_build(timeout=slice_seconds):
            return True
        if not daemon.is_running():
            return daemon.wait_for_first_build(timeout=0)
        current = _build_progress_signature(daemon)
        now = time.monotonic()
        if current != last:
            last, quiet_since = current, now
        elif now - quiet_since >= quiet:
            return False


def test_fresh_install_task_context_callback_reload_and_repo_isolation(
    tmp_path, monkeypatch, source_graph_writers
):
    repo_a = tmp_path / "repo_a"
    repo_b = tmp_path / "repo_b"
    repo_a.mkdir()
    repo_b.mkdir()
    # Teardown stops both repositories' writers, InitRepo's daemons and the stdio MCP
    # child's, and proves that none is left running (NF-2026-01097).
    source_graph_writers.repos.extend((repo_a, repo_b))
    # A first index is useful only if it sees real language surfaces.  Keep a
    # Python and PHP function in the portable gate (PHP was a real fresh-install
    # zero-file regression, not optional coverage). Materialize the repository
    # sources before InitRepo so this gate qualifies the first canonical
    # generation rather than racing a background scan against test-fixture
    # creation; post-init file convergence is covered by the single-file and
    # daemon refresh suites.
    (repo_a / "app.py").write_text("def python_probe():\n    return 1\n", encoding="utf-8")
    (repo_a / "app.php").write_text("<?php function php_probe() { return 1; }\n", encoding="utf-8")
    base_oid = "qualification-base-oid"
    init_a = repository_bootstrap.initialize_repository_full(repo_a)
    init_b = repository_bootstrap.initialize_repository_full(repo_b)
    assert init_a["ok"] is True and init_b["ok"] is True

    # InitRepo owns automatic indexing.  Synchronize with that canonical
    # daemon instead of racing it with a second direct writer: on a fast host
    # the first build can already include both files, while on a slower host a
    # follow-up refresh indexes them.  Both outcomes are correct; the portable
    # release invariant is a ready, queryable graph containing both surfaces.
    daemon = source_graph_daemon.get_daemon(repo_a)
    assert daemon is not None
    assert _wait_for_first_build_progressing(daemon), (
        "initial Source Graph build never completed"
    )
    refreshed = daemon.refresh_now()
    assert refreshed["ok"] is True, refreshed
    assert refreshed["status"] == source_graph_daemon.STATUS_READY, refreshed
    assert refreshed["last_report"]["errors"] == [], refreshed
    # Two code surfaces plus the three repository instruction documents
    # projected by InitRepo and indexed as documentation evidence.
    assert refreshed["last_report"]["files_seen"] == 5, refreshed
    graph = source_graph.connect(source_graph.resolve_db_path(repo_a))
    try:
        assert source_graph.func(graph, "python_probe")
        assert source_graph.func(graph, "php_probe")
    finally:
        graph.close()

    monkeypatch.setattr(core, "_claude_manager_identity", lambda: None)
    monkeypatch.setattr(core, "_codex_manager_identity", _manager_identity)
    _bind(monkeypatch, repo_a)
    card_a = _create()
    _bind(monkeypatch, repo_b)
    card_b = _create()
    assert card_a["origin_thread_id"] == THREAD_ID
    assert card_b["origin_thread_id"] == THREAD_ID

    _bind(monkeypatch, repo_a)
    actor = {
        "role": "manager",
        "actor_id": THREAD_ID,
        "task_id": "",
        "provider": "codex",
        "session_id": THREAD_ID,
    }
    checkpoint = context_writes.session_write(
        repo_a,
        actor=actor,
        action="checkpoint",
        topic="qualification",
        content="fresh install context survives reload",
        idempotency_key="qualification:session:checkpoint:0001",
        provenance="release-qualification",
    )
    assert checkpoint["ok"] is True

    claimed = task_engine.claim_start_exact(
        repo_a, TASK_ID, RUNNER, TOPIC, request_id="qualification-request"
    )
    assert claimed["ok"] is True, claimed
    task_card = task_store.get_task(repo_a, TASK_ID)
    assert task_card is not None
    claim_epoch = int(task_card["claim_epoch"])
    attempt_artifact_manifest = process_launcher.attempt_artifacts.persist_json_bundle(
        repo_a / ".aiworkhub" / "attempt-artifacts" / "qualification-request",
        attempt_id="qualification-request",
        payloads={
            "metadata": {"task_id": TASK_ID, "request_id": "qualification-request"},
            "diff": {"changed_paths": [], "changed_path_hashes": {}},
            "validation": {"checks": [{"ok": True}]},
            "review": {"status": "review_ready"},
            "usage": {"events": []},
        },
    )
    reviewed = task_engine.mark_terminal_review(
        repo_a,
        TASK_ID,
        RUNNER,
        "review_ready",
        evidence={
            "request_id": "qualification-request",
            "request_identity": {"request_id": "qualification-request"},
            "workspace": {"base_oid": base_oid},
            "changed_paths": [],
            "changed_path_hashes": {},
            "attempt_artifact_manifest": attempt_artifact_manifest,
            "validation": [{"ok": True}],
            "required_outputs": [{"ok": True}],
        },
    )
    assert reviewed["ok"] is True and reviewed["callback_enqueued"] is True

    callback_db = callback_store.open_db(callback_store.resolve_db_path(repo_a))
    try:
        callback_store.init_db(callback_db)
        batch = callback_store.claim_pending_callback_batch(callback_db, provider="codex")
        assert batch is not None
        assert [member["task_id"] for member in batch["members"]] == [TASK_ID]
        callback_store.mark_batch_delivered(
            callback_db, batch["batch_id"], batch["lease_id"]
        )
        callback_db.commit()
    finally:
        callback_db.close()

    # Use the production post-promotion receipt builder for this no-write
    # qualification, then let task_engine perform the durable acceptance.
    receipt = process_launcher._accepted_outcome_receipt(
        repo_a,
        task_id=TASK_ID,
        request_id="qualification-request",
        claim_epoch=claim_epoch,
        base_oid=base_oid,
        promoted_paths=[],
        changed_path_hashes={},
        attempt_artifact_manifest=attempt_artifact_manifest,
    )
    assert receipt["task_id"] == TASK_ID
    accepted = task_engine.accept_review(
        repo_a,
        TASK_ID,
        runner=RUNNER,
        topic=TOPIC,
        request_id="qualification-request",
        evidence={
            "promoted_paths": [],
            "validation": [{"ok": True}],
            "required_outputs": [{"ok": True}],
            "attempt_artifact_manifest": attempt_artifact_manifest,
        },
        accepted_outcome_receipt=receipt,
    )
    assert accepted["ok"] is True, accepted

    replayed = task_engine.accept_review(
        repo_a,
        TASK_ID,
        runner=RUNNER,
        topic=TOPIC,
        request_id="qualification-request",
        evidence={"promoted_paths": []},
        accepted_outcome_receipt=receipt,
    )
    assert replayed["ok"] is True, replayed
    replayed_card = json.loads(replayed["stdout"])
    assert replayed_card["already_accepted"] is True
    assert replayed_card["accepted_outcome_receipt"] == receipt
    events = task_store.get_task_events(repo_a, TASK_ID)
    assert [event["event"] for event in events].count("accept_review") == 1

    # Reload/restart recovery is an idempotent InitRepo plus a fresh stdio MCP
    # child.  The accepted row and the other repository's pending same-id row
    # must remain independent.
    restarted = repository_bootstrap.initialize_repository_full(repo_a)
    assert restarted["ok"] is True
    assert task_store.get_task(repo_a, TASK_ID)["status"] == "finished"
    assert task_store.get_task(repo_b, TASK_ID)["status"] == "pending"
    assert source_graph_daemon.stop_daemon(repo_a) is True
    names = _stdio_tool_names(repo_a, source_graph_writers.children)
    for required in {
        "aiworkhub_repo_current",
        "aiworkhub_manager_source_graph_query",
        "aiworkhub_task_show",
    }:
        assert required in names


def test_remote_ssh_release_contract_uses_workspace_extension_kind():
    if os.environ.get("AIWORKHUB_QUALIFICATION_MODE") != "remote_ssh_contract":
        return
    package = Path(__file__).resolve().parents[1] / "vscode-extension" / "package.json"
    payload = json.loads(package.read_text(encoding="utf-8"))
    assert "workspace" in payload["extensionKind"]
