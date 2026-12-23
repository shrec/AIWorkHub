"""NF-2026-03074: the opt-in --launch-card stage of scripts/first_contact_canary.py.

Every run drives the whole stage against a fake stdio MCP server written by the
test: no provider, no network. The fake logs its environment and every tool
call, so the tests can assert what the canary did and never did.
"""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "first_contact_canary.py"
HELPERS = ROOT / "tests" / "test_first_contact_canary_nf03069.py"
OUTCOME_STEP_NAMES = ["outcome_card", "outcome_worker", "outcome_decision"]
NO_FLAG_KEYS = {
    "schema_id", "run_id", "os", "python_version", "aiworkhub_revision", "repository_url",
    "repository_revision", "corpus_id", "provider_tokens", "network_used", "room", "steps",
    "summary", "exit_code",
}
FORBIDDEN_TOOLS = ("aiworkhub_agent_accept_review",)


def _load(path: Path, name: str):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


helpers = _load(HELPERS, "first_contact_canary_nf03069_helpers")
requires_git = helpers.requires_git

FAKE_SERVER = r'''
import json, os, sqlite3, subprocess, sys

scenario, log_path = sys.argv[1], sys.argv[2]
room = os.environ.get("AIWORKHUB_REPO", "")
events = os.path.join(room, ".aiworkhub", "fake_task_events.sqlite")
config = os.path.join(room, ".aiworkhub", "config", "auto_accept.json")
state = {"status_calls": 0, "task_id": "", "commit": ""}


def log(entry):
    with open(log_path, "a", encoding="utf-8") as handle:
        handle.write(json.dumps(entry) + "\n")


def event(name, payload):
    with sqlite3.connect(events) as conn:
        conn.execute(
            "CREATE TABLE IF NOT EXISTS task_events(event_id INTEGER PRIMARY KEY, task_id TEXT,"
            " event TEXT, runner TEXT, payload_json TEXT, created_at TEXT)"
        )
        conn.execute(
            "INSERT INTO task_events(task_id, event, runner, payload_json, created_at) VALUES (?,?,?,?,?)",
            (state["task_id"], name, "auto_accept_lane", json.dumps(payload), "now"),
        )
    conn.close()


def git(*args):
    argv = ["git", "-C", room, "-c", "user.name=lane", "-c", "user.email=lane@example.invalid",
            "-c", "commit.gpgsign=false", *args]
    return subprocess.run(argv, capture_output=True, text=True, check=True).stdout.strip()


def accept(request_id):
    if not state["commit"]:
        with open(os.path.join(room, "pkg", "mod.py"), "a", encoding="utf-8") as handle:
            handle.write("\n\ndef sub(a, b):\n    return a - b\n")
        git("add", "pkg/mod.py")
        git("commit", "-q", "-m", "accept " + state["task_id"])
        state["commit"] = git("rev-parse", "HEAD")
        event("auto_accepted", {"request_id": request_id, "commit_sha": state["commit"]})
        log({"kind": "commit", "sha": state["commit"]})


def lifecycle(n):
    """(request_id, card status, substatus) for status call ``n``."""
    if scenario in ("accepted", "slow_launch", "declined", "worker_failed"):
        if n == 1:
            return "r1", "processing", ""
        if scenario == "worker_failed":
            return "r1", "review", "worker_failed"
        if scenario in ("accepted", "slow_launch") and n >= 3:
            # Like the real lane: the card is stored finished before the commit exists.
            if n >= 5:
                accept("r1")
            return "r1", "finished", "accepted"
        if scenario == "declined" and n >= 3:
            event("auto_accept_declined", {"request_id": "r1", "reasons": ["risk_tier_high", "neighbour_tests_failed"]})
        return "r1", "review", "review_ready"
    if scenario == "relaunch":
        steps = [("r1", "processing", ""), ("r1", "review", "validation_failed"), ("r2", "pending", ""),
                 ("r2", "processing", ""), ("r2", "review", "review_ready")]
        if n <= len(steps):
            return steps[n - 1]
        accept("r2")
        return "r2", "finished", "accepted"
    return "r1", "processing", ""


def tool(name, arguments):
    if name == "aiworkhub_task_create":
        state["task_id"] = arguments["task_id"]
        return {"ok": True, "task_id": arguments["task_id"]}
    if name == "aiworkhub_agent_launch_task":
        if scenario == "dies":
            os._exit(3)
        if scenario in ("slow_launch", "slow_refusal"):
            return {"ok": None, "state": "dispatching", "request_id": "r1", "task_id": state["task_id"]}
        return {"ok": True, "request_id": "r1"}
    if name == "aiworkhub_agent_task_status":
        if arguments.get("request_id") and scenario in ("slow_launch", "slow_refusal"):
            state["dispatch_calls"] = state.get("dispatch_calls", 0) + 1
            done = "running" if scenario == "slow_launch" else "blocked"
            current = "dispatching" if state["dispatch_calls"] < 3 else done
            event_row = {"state": current}
            if current == "blocked" and arguments.get("detail") == "full":
                event_row["blocked_reason"] = "adapter_missing"
            return {"ok": True, "request_id": "r1", "state": current, "latest_event": event_row}
        state["status_calls"] += 1
        request_id, status, substatus = lifecycle(state["status_calls"])
        reply = {
            "ok": True, "task_id": state["task_id"], "request_id": request_id, "state": substatus or "running",
            "task_card": {"task_id": state["task_id"], "status": status, "substatus": substatus,
                          "current_request_id": request_id},
            "required_reviewer_lenses": ["correctness", "scope"],
        }
        if substatus == "worker_failed":
            reply["first_failure"] = {"failure_kind": "worker_failed", "error": "worker_failed:provider_no_effect"}
        return reply
    if name == "aiworkhub_agent_cancel_task":
        return {"ok": True, "request_id": arguments["request_id"], "state": "cancel_requested"}
    if name == "aiworkhub_task_cost_ledger":
        rows = [{"task_id": state["task_id"], "cost_usd": 0.42, "total_tokens": 1234}] if scenario == "accepted" else []
        return {"ok": True, "tasks": rows}
    return {"ok": False, "error": "unknown_tool:" + name}


def reply(message_id, result):
    sys.stdout.write(json.dumps({"jsonrpc": "2.0", "id": message_id, "result": result}) + "\n")
    sys.stdout.flush()


log({
    "kind": "start",
    "env_names": sorted(os.environ),
    "aiworkhub_env": {k: v for k, v in os.environ.items() if k.startswith("AIWORKHUB_")},
    "auto_accept": open(config, encoding="utf-8").read() if os.path.exists(config) else None,
})
for raw in iter(sys.stdin.buffer.readline, b""):
    message = json.loads(raw)
    if "id" not in message:
        continue
    if message["method"] == "initialize":
        reply(message["id"], {"protocolVersion": "2025-06-18", "capabilities": {},
                              "serverInfo": {"name": "AIWorkHub MCP", "version": "0"}})
        continue
    params = message.get("params") or {}
    log({"kind": "call", "tool": params.get("name"), "arguments": params.get("arguments")})
    payload = tool(params.get("name"), params.get("arguments") or {})
    reply(message["id"], {"content": [{"type": "text", "text": json.dumps(payload)}], "isError": False})
log({"kind": "stdin_closed"})
'''

CARD = {
    "title": "Add a subtract helper",
    "objective": "Add sub(a, b) to pkg/mod.py and a test for it.",
    "acceptance": ["sub(3, 1) == 2"],
    "allowed_writes": ["pkg/mod.py", "tests/test_mod.py"],
    "read_first": ["pkg/mod.py", "tests/test_mod.py"],
    "required_outputs": ["pkg/mod.py", "tests/test_mod.py"],
    "validation": ["python -m pytest -q tests/test_mod.py"],
}


@pytest.fixture()
def canary(tmp_path, monkeypatch):
    module = _load(SCRIPT, "first_contact_canary_nf03074")
    base = tmp_path / "hub" / ".aiworkhub" / "runtime" / "first_contact"
    monkeypatch.setattr(module, "room_base", lambda: base)
    monkeypatch.setattr(module, "POLL_SECONDS", 0.01)
    monkeypatch.setattr(module, "events_db", lambda room: room / ".aiworkhub" / "fake_task_events.sqlite")
    return module


def _card_file(tmp_path: Path, card: dict | None = None) -> Path:
    path = tmp_path / "card.json"
    path.write_text(json.dumps(card if card is not None else CARD), encoding="utf-8")
    return path


def _fast_prelude(canary, monkeypatch) -> None:
    """The steps before the stage are covered by the nf03069 tests; here they are stubbed.

    clean_room (a real git clone, so the accepted commit is checked for real) and
    bootstrap still run; index, toolchain probes and card expansion do not.
    """
    for name in ("_index_cold", "_index_warm", "_exclusions", "_toolchain", "_validation", "_card"):
        monkeypatch.setattr(canary, name, lambda _ctx: ("pass", "", {"stubbed": True}))


def _run(canary, tmp_path, monkeypatch, scenario: str, *extra: str, card: dict | None = None):
    _fast_prelude(canary, monkeypatch)
    # Every server reply is bounded: a stuck test fails in about a minute, never hangs.
    monkeypatch.setattr(canary, "CANCEL_MARGIN_SECONDS", 15.0)
    source = helpers._make_source(tmp_path / "src_repo")
    fake = tmp_path / "fake_server.py"
    fake.write_text(FAKE_SERVER, encoding="utf-8")
    log = tmp_path / "server_log.jsonl"
    monkeypatch.setattr(canary, "server_command", lambda: [sys.executable, str(fake), scenario, str(log)])
    out = tmp_path / "out" / "artifact.json"
    code = canary.main([
        "--source", str(source), "--out", str(out), "--launch-card", str(_card_file(tmp_path, card)),
        "--runner", "claude_opus-5", "--adapter-id", "claude_cli", "--deadline-seconds", "45", *extra,
    ])
    text = out.read_text(encoding="utf-8")
    entries = [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()] if log.exists() else []
    return code, json.loads(text), text, entries


def _calls(entries: list[dict]) -> list[str]:
    return [entry["tool"] for entry in entries if entry["kind"] == "call"]


def _assert_canary_only_observed(canary, artifact: dict, entries: list[dict]) -> None:
    calls = _calls(entries)
    assert set(calls) <= set(canary.OUTCOME_TOOLS), calls
    for name in calls:
        assert name not in FORBIDDEN_TOOLS and "accept_review" not in name and "dispos" not in name
    assert artifact["outcome"]["server"]["calls"] == calls
    server = artifact["outcome"]["server"]
    assert server["server_exited"] is True
    # Probed on POSIX (process group); a Windows tree is null with its reason, never a guessed true.
    expected = (None, "tree_unprobed_on_windows") if sys.platform == "win32" else (True, "")
    assert (server["tree_gone"], server["tree_reason"]) == expected
    assert artifact["room"]["removed"] is True
    assert not any(canary.room_base().iterdir())


@requires_git
def test_accepted_card_is_pass_with_commit_cost_and_route(canary, tmp_path, monkeypatch):
    config_rel = Path(".aiworkhub", "config", "auto_accept.json")
    calling = ROOT / config_rel
    before = calling.read_bytes() if calling.exists() else None
    monkeypatch.setenv("AIWORKHUB_REPO", str(ROOT))
    monkeypatch.setenv("AIWORKHUB_MANAGER_SESSION_ID", "calling-manager")
    monkeypatch.setenv("CODEX_THREAD_ID", "calling-thread")

    code, artifact, text, entries = _run(canary, tmp_path, monkeypatch, "accepted")

    steps = helpers._steps(artifact)
    assert code == 0, artifact["steps"]
    assert [row["name"] for row in artifact["steps"]] == helpers.STEP_NAMES + OUTCOME_STEP_NAMES
    for name in OUTCOME_STEP_NAMES:
        assert steps[name]["state"] == "pass", steps[name]
        assert set(steps[name]) == {"name", "state", "reason", "elapsed_seconds", "facts"}
    outcome = artifact["outcome"]
    commit = next(entry["sha"] for entry in entries if entry["kind"] == "commit")
    assert outcome["decision"] == "accepted"
    assert outcome["accepted_commit"] == commit
    assert outcome["changed_paths"] == ["pkg/mod.py"]
    assert outcome["request_ids"] == ["r1"]
    assert [a["state"] for a in outcome["attempts"]] == ["accepted"]
    assert (outcome["runner"], outcome["adapter_id"], outcome["model"]) == ("claude_opus-5", "claude_cli", None)
    assert outcome["reviewers"] == 2
    assert outcome["cost_usd"] == 0.42 and outcome["tokens"] == 1234
    assert artifact["provider_tokens"] == 1234 and artifact["network_used"] is True
    assert set(outcome["elapsed_seconds"]) == {"create_launch", "worker", "review", "accept"}
    assert all(value is not None for value in outcome["elapsed_seconds"].values())
    # auto_accept.json existed only inside the room; the calling checkout is untouched.
    start = next(entry for entry in entries if entry["kind"] == "start")
    assert json.loads(start["auto_accept"]) == {"enabled": True}
    assert (calling.read_bytes() if calling.exists() else None) == before
    # The server was bound to the room, never to the caller's repository or session.
    room = Path(start["aiworkhub_env"]["AIWORKHUB_REPO"])
    assert room.name == "repo" and room.parent.parent == canary.room_base()
    assert start["aiworkhub_env"]["AIWORKHUB_REPO_ROOT"] == str(room)
    assert "AIWORKHUB_MANAGER_SESSION_ID" not in start["env_names"]
    assert "CODEX_THREAD_ID" not in start["env_names"]
    assert entries[-1]["kind"] == "stdin_closed"  # shut down through its stdin
    _assert_canary_only_observed(canary, artifact, entries)
    helpers._assert_no_host_leak(text, tmp_path, Path.home(), ROOT)


def test_server_env_holds_the_room_and_drops_caller_routes(canary, tmp_path, monkeypatch):
    room = tmp_path / "run" / "repo"
    monkeypatch.setenv("AIWORKHUB_REPO", str(ROOT))
    monkeypatch.setenv("AIWORKHUB_REPO_ROOT", str(ROOT))
    monkeypatch.setenv("AIWORKHUB_MANAGER_SESSION_ID", "calling-manager")
    monkeypatch.setenv("AIWORKHUB_CALLBACK_ROUTE", "calling-route")
    for name in canary.MANAGER_ROUTE_ENV_VARS:
        monkeypatch.setenv(name, "calling")
    monkeypatch.setenv("FIRST_CONTACT_UNRELATED", "kept")

    env = canary.server_env(room)

    assert {k: v for k, v in env.items() if k.startswith("AIWORKHUB_")} == {
        "AIWORKHUB_MCP_STDIO_BACKEND": "stdlib",
        "AIWORKHUB_REPO": str(room),
        "AIWORKHUB_REPO_ROOT": str(room),
        "AIWORKHUB_ALLOW_WRITES": "1",
        "AIWORKHUB_ALLOW_LAUNCH": "1",
    }
    assert not set(canary.MANAGER_ROUTE_ENV_VARS) & set(env)
    assert env["FIRST_CONTACT_UNRELATED"] == "kept"
    assert canary.server_command()[1:] == ["-m", "aiworkhub.server"]


@requires_git
def test_declined_card_is_unknown_with_the_lane_reasons(canary, tmp_path, monkeypatch):
    code, artifact, text, entries = _run(canary, tmp_path, monkeypatch, "declined")

    steps = helpers._steps(artifact)
    assert code == 0, artifact["steps"]
    assert steps["outcome_worker"]["state"] == "pass"
    decision = steps["outcome_decision"]
    assert decision["state"] == "unknown"
    assert decision["reason"] == "auto_accept_declined:risk_tier_high,neighbour_tests_failed"
    outcome = artifact["outcome"]
    assert outcome["decision"] == "declined"
    assert outcome["decline_reasons"] == ["risk_tier_high", "neighbour_tests_failed"]
    assert outcome["accepted_commit"] is None
    # The ledger has no row: null plus a reason, never a guessed 0.
    assert outcome["cost_usd"] is None and outcome["cost_reason"] == "ledger_has_no_row_for_task"
    assert outcome["tokens"] is None and artifact["provider_tokens"] is None
    _assert_canary_only_observed(canary, artifact, entries)
    helpers._assert_no_host_leak(text, tmp_path, Path.home(), ROOT)


@requires_git
def test_failed_worker_is_fail_classified_by_the_product_taxonomy(canary, tmp_path, monkeypatch):
    monkeypatch.setattr(canary, "FAILED_SETTLE_SECONDS", 0.0)
    code, artifact, _text, entries = _run(canary, tmp_path, monkeypatch, "worker_failed")

    steps = helpers._steps(artifact)
    assert code == 1
    assert steps["outcome_worker"]["state"] == "unknown"
    assert steps["outcome_worker"]["reason"] == "worker_terminal:worker_failed"
    assert steps["outcome_decision"]["state"] == "fail"
    assert steps["outcome_decision"]["reason"] == "card_failed:worker_failed"
    (attempt,) = artifact["outcome"]["attempts"]
    assert attempt["request_id"] == "r1" and attempt["state"] == "worker_failed"
    assert attempt["failure_kind"] == "worker_failed"
    assert attempt["reason"] == "worker_failed:provider_no_effect"
    from aiworkhub import terminal_failure_classification

    expected = terminal_failure_classification.failure_disposition_from_substatus(
        terminal_substatus="worker_failed", reason="worker_failed:provider_no_effect"
    )
    assert attempt["cause"] == expected.get("cause")
    assert attempt["failure_class"] == expected.get("failure_class")
    _assert_canary_only_observed(canary, artifact, entries)


@requires_git
def test_relaunch_is_followed_to_the_newer_request(canary, tmp_path, monkeypatch):
    code, artifact, _text, entries = _run(canary, tmp_path, monkeypatch, "relaunch")

    steps = helpers._steps(artifact)
    assert code == 0, artifact["steps"]
    assert steps["outcome_worker"]["reason"] == "worker_terminal:validation_failed"
    assert steps["outcome_decision"]["state"] == "pass", steps["outcome_decision"]
    outcome = artifact["outcome"]
    assert outcome["request_ids"] == ["r1", "r2"]
    assert [(a["request_id"], a["state"]) for a in outcome["attempts"]] == [
        ("r1", "validation_failed"),
        ("r2", "accepted"),
    ]
    assert outcome["decision"] == "accepted"
    assert _calls(entries).count("aiworkhub_agent_launch_task") == 1  # the product relaunched, not the canary
    _assert_canary_only_observed(canary, artifact, entries)


@requires_git
def test_a_launch_past_the_reply_bound_is_followed_not_called_refused(canary, tmp_path, monkeypatch):
    code, artifact, _text, entries = _run(canary, tmp_path, monkeypatch, "slow_launch")

    steps = helpers._steps(artifact)
    assert code == 0, artifact["steps"]
    assert steps["outcome_worker"]["state"] == "pass", steps["outcome_worker"]
    assert artifact["outcome"]["decision"] == "accepted"
    assert _calls(entries).count("aiworkhub_agent_launch_task") == 1
    _assert_canary_only_observed(canary, artifact, entries)


@requires_git
def test_a_slow_launch_that_ends_refused_is_named_and_not_polled_to_the_deadline(canary, tmp_path, monkeypatch):
    code, artifact, _text, entries = _run(canary, tmp_path, monkeypatch, "slow_refusal")

    steps = helpers._steps(artifact)
    assert code == 1
    assert steps["outcome_worker"]["state"] == "fail"
    assert steps["outcome_worker"]["reason"] == "launch_refused:adapter_missing"
    assert artifact["outcome"]["cancelled"] == []
    _assert_canary_only_observed(canary, artifact, entries)


@requires_git
def test_deadline_cancels_the_worker_before_closing(canary, tmp_path, monkeypatch):
    code, artifact, _text, entries = _run(canary, tmp_path, monkeypatch, "deadline", "--deadline-seconds", "1")

    steps = helpers._steps(artifact)
    assert code == 0, artifact["steps"]
    assert steps["outcome_worker"]["state"] == "unknown"
    assert steps["outcome_worker"]["reason"] == canary.DEADLINE_REASON
    assert steps["outcome_decision"]["reason"] == canary.DEADLINE_REASON
    cancels = [entry for entry in entries if entry["kind"] == "call" and entry["tool"] == "aiworkhub_agent_cancel_task"]
    assert [c["arguments"] for c in cancels] == [{"request_id": "r1", "reason": canary.CANCEL_REASON}]
    assert artifact["outcome"]["cancelled"] == [{"request_id": "r1", "ok": True}]
    assert artifact["outcome"]["decision"] == "deadline"
    kinds = [entry["kind"] for entry in entries]
    assert kinds.index("stdin_closed") > max(i for i, e in enumerate(entries) if e in cancels)
    _assert_canary_only_observed(canary, artifact, entries)


@requires_git
def test_server_dying_mid_run_is_a_named_fail_and_the_room_is_removed(canary, tmp_path, monkeypatch):
    code, artifact, text, entries = _run(canary, tmp_path, monkeypatch, "dies")

    steps = helpers._steps(artifact)
    assert code == 1
    assert steps["outcome_card"]["state"] == "pass"
    assert steps["outcome_worker"]["state"] == "fail"
    assert steps["outcome_worker"]["reason"].startswith("mcp_server:server_"), steps["outcome_worker"]
    assert steps["outcome_decision"]["reason"] == "skipped:outcome_worker_failed"
    assert artifact["outcome"]["server"]["exit_code"] == 3
    _assert_canary_only_observed(canary, artifact, entries)
    helpers._assert_no_host_leak(text, tmp_path, Path.home(), ROOT)


@requires_git
def test_the_real_server_stores_the_card_for_the_rooms_own_manager_seat(canary, tmp_path, monkeypatch):
    """No fake here: ``aiworkhub_task_create`` refuses a server without a verified manager."""
    _fast_prelude(canary, monkeypatch)
    for name in ("_outcome_worker", "_outcome_decision"):  # nothing is launched
        monkeypatch.setattr(canary, name, lambda _ctx: ("pass", "", {"stubbed": True}))
    monkeypatch.setenv("AIWORKHUB_MANAGER_SESSION_ID", "calling-manager")
    source = helpers._make_source(tmp_path / "src_repo")
    out = tmp_path / "artifact.json"

    canary.main([
        "--source", str(source), "--out", str(out), "--launch-card", str(_card_file(tmp_path)),
        "--runner", "claude_opus-5", "--adapter-id", "claude_cli", "--deadline-seconds", "300",
    ])

    text = out.read_text(encoding="utf-8")
    artifact = json.loads(text)
    step = helpers._steps(artifact)["outcome_card"]
    assert (step["state"], step["reason"]) == ("pass", ""), step
    assert step["facts"]["stored"] is True
    assert artifact["outcome"]["server"]["calls"] == ["aiworkhub_task_create"]
    assert artifact["room"]["removed"] is True  # the seat's token and record go with the room
    helpers._assert_no_host_leak(text, tmp_path, Path.home(), ROOT)


def test_a_refusal_is_named_wherever_the_server_put_it(canary):
    refused = {"ok": False, "returncode": 126, "stderr": "manager_identity_required:task_create"}
    assert canary._reply_reason(refused) == "manager_identity_required:task_create"
    assert canary._reply_reason({"ok": False, "stderr": ""}) == "no_reason_named"


@requires_git
def test_card_with_an_unknown_key_is_refused_by_name_before_any_server(canary, tmp_path, monkeypatch):
    code, artifact, _text, entries = _run(
        canary, tmp_path, monkeypatch, "accepted", card={**CARD, "bogus": 1, "task_id": "x"}
    )

    steps = helpers._steps(artifact)
    assert code == 1
    assert steps["outcome_card"]["state"] == "fail"
    assert steps["outcome_card"]["reason"] == "card_key_set_by_canary:task_id"
    assert steps["outcome_worker"]["reason"] == "skipped:outcome_card_failed"
    assert entries == []  # no server was started
    assert artifact["outcome"]["server"] is None
    assert artifact["room"]["removed"] is True


def test_card_shape_refusals_name_the_cause(canary, tmp_path):
    def refusal(card) -> str:
        with pytest.raises(canary._CardRefused) as caught:
            canary._load_card(_card_file(tmp_path, card))
        return str(caught.value)

    assert refusal({**CARD, "bogus": 1}) == "card_unknown_keys:bogus"
    assert refusal({k: v for k, v in CARD.items() if k != "validation"}) == "card_missing_keys:validation"
    assert refusal({**CARD, "acceptance": "one"}) == "card_field_invalid:acceptance"
    assert refusal([CARD]) == "card_not_object"
    assert canary._load_card(_card_file(tmp_path, {**CARD, "work_kind": "code"}))["work_kind"] == "code"


@requires_git
def test_launch_options_are_refused_without_the_flag_and_incomplete_with_it(canary, tmp_path, capsys):
    source = helpers._fake_clone(tmp_path / "src_repo")
    assert canary.main(["--source", str(source), "--runner", "x"]) == 2
    assert "launch_options_without_launch_card:runner" in capsys.readouterr().err
    card = str(_card_file(tmp_path))
    assert canary.main(["--source", str(source), "--launch-card", card, "--adapter-id", "a"]) == 2
    assert "launch_card_requires_runner" in capsys.readouterr().err
    argv = ["--source", str(source), "--launch-card", card, "--runner", "r", "--adapter-id", "a"]
    assert canary.main([*argv, "--deadline-seconds", "0"]) == 2
    assert "deadline_seconds_invalid" in capsys.readouterr().err
    assert not canary.room_base().exists()


def test_tool_outside_the_allowlist_is_refused_before_it_is_sent(canary, tmp_path):
    server = canary._McpServer(["unused"], {}, tmp_path, 1.0)
    for name in FORBIDDEN_TOOLS:
        with pytest.raises(ValueError, match=f"tool_not_allowed:{name}"):
            server.call_tool(name, {})
    assert server.calls == [] and server.proc is None
    assert not any("accept_review" in name or "dispos" in name for name in canary.OUTCOME_TOOLS)


@requires_git
def test_without_the_flag_the_artifact_is_unchanged(canary, tmp_path, monkeypatch):
    def no_server():
        raise AssertionError("no server may start without --launch-card")

    monkeypatch.setattr(canary, "server_command", no_server)
    _fast_prelude(canary, monkeypatch)  # the unstubbed run is test_small_repository_* in nf03069
    source = helpers._make_source(tmp_path / "src_repo")
    out = tmp_path / "artifact.json"

    code = canary.main(["--source", str(source), "--out", str(out)])

    artifact = json.loads(out.read_text(encoding="utf-8"))
    assert code == 0, artifact["steps"]
    assert set(artifact) == NO_FLAG_KEYS
    assert [row["name"] for row in artifact["steps"]] == helpers.STEP_NAMES
    assert artifact["provider_tokens"] == 0 and artifact["network_used"] is False
