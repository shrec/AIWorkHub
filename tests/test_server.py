from __future__ import annotations

import builtins
import hashlib
import importlib.util
import io
import json
import os
import subprocess
import sqlite3
import sys
from pathlib import Path

_SRC = Path(__file__).resolve().parents[1] / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from aiworkhub import server  # noqa: E402


def test_needfix_closed_gate_refuses_before_normalization_or_storage(monkeypatch) -> None:
    monkeypatch.setattr(server.core, "writes_allowed", lambda: False)

    def forbidden(*args, **kwargs):
        raise AssertionError("closed gate touched normalization, repository or storage")

    monkeypatch.setattr(server.needfix_store, "normalize_kind", forbidden)
    monkeypatch.setattr(server.core, "repo_root", forbidden)
    monkeypatch.setattr(server.core, "needfix_add", forbidden)
    monkeypatch.setattr(server.needfix_store, "update_needfix", forbidden)
    expected = {"ok": False, "error": "write_gate_closed"}
    assert server.needfix_add("closed", "closed", kind="observability") == expected
    assert server.needfix_update("missing", kind="observability") == expected


def test_needfix_closed_startup_sdk_and_dependency_free_dispatch(tmp_path) -> None:
    script = """
try:
    import sitecustomize  # noqa: F401 - -S skips site; the AppContainer lane shim must still load
except ImportError:
    pass
import asyncio
import importlib.util
import json
import os
import sys
from pathlib import Path
from aiworkhub import needfix_store, task_store
root = Path(sys.argv[1])
root.mkdir()
assert task_store.initialize_repository(root)["ok"]
seed = needfix_store.add_needfix(root, title="Fixture seed", description="Existing row before closed startup")
os.environ["AIWORKHUB_REPO"] = str(root)
from aiworkhub import server
assert not server.core.writes_allowed()
# Same manager identity stub as _difficulty_repo; this is not live auth evidence.
server.core._claude_manager_identity = lambda: None
server.core._codex_manager_identity = lambda: {
    "provider": "codex", "session_id": "019f5097-6dbe-7172-870a-945afc5f3bfa",
    "thread_id": "019f5097-6dbe-7172-870a-945afc5f3bfa",
}
before_count = server.core.needfix_count()
before_row = needfix_store.get_needfix(root, seed["id"])
originals = (
    (server.core, "repo_root", server.core.repo_root),
    (server.core, "needfix_add", server.core.needfix_add),
    (needfix_store, "normalize_kind", needfix_store.normalize_kind),
    (needfix_store, "update_needfix", needfix_store.update_needfix),
)
def forbidden(*args, **kwargs):
    raise AssertionError("closed dispatch accessed normalization, repository or storage")
for module, name, original in originals:
    setattr(module, name, forbidden)
for name, arguments in (
    ("aiworkhub_needfix_add", {"title": "Closed startup", "description": "Must not persist"}),
    ("aiworkhub_needfix_update", {"needfix_id": seed["id"], "title": "Must not change"}),
):
    if server._MCP_SDK_AVAILABLE:
        result = asyncio.run(server.mcp._tool_manager.get_tool(name).run(arguments))
    else:
        assert importlib.util.find_spec("mcp") is None
        assert importlib.util.find_spec("pydantic") is None
        envelope = server._stdio_tools_call(server.mcp._tools, {"name": name, "arguments": arguments})
        result = json.loads(envelope["content"][0]["text"])
    assert result == {"ok": False, "error": "write_gate_closed"}, result
for module, name, original in originals:
    setattr(module, name, original)
assert server.core.needfix_count() == before_count == 1
assert needfix_store.get_needfix(root, seed["id"]) == before_row
print("closed startup unchanged")
"""
    for backend in ("sdk", "stdlib"):
        # Extend PYTHONPATH, never replace it: the AppContainer validation lane puts
        # its path-resolution shim there (NF-2026-01176). That PYTHONPATH also carries
        # site-packages, so the -S child drops every entry holding the SDK, or -S could
        # not hide mcp/pydantic (NF-2026-01489).
        inherited = [p for p in os.environ.get("PYTHONPATH", "").split(os.pathsep) if p]
        if backend == "stdlib":
            inherited = [p for p in inherited if not (Path(p, "mcp").is_dir() or Path(p, "pydantic").is_dir())]
        child_path = os.pathsep.join([str(_SRC), *inherited])
        env = dict(os.environ, AIWORKHUB_ALLOW_WRITES="0", PYTHONPATH=child_path)
        env["AIWORKHUB_MCP_STDIO_BACKEND"] = backend
        argv = [sys.executable] + (["-S"] if backend == "stdlib" else [])
        # Child startup slows with xdist load, so the budget scales with core count (NF-2026-01710).
        child_timeout_s = 30 * max(1, min(os.cpu_count() or 1, 16))
        result = subprocess.run(
            argv + ["-c", script, str(tmp_path / backend)], env=env,
            capture_output=True, text=True, timeout=child_timeout_s,
        )
        assert result.returncode == 0, result.stderr
        assert result.stdout.strip() == "closed startup unchanged"


def test_needfix_schema_hints_stdlib_keeps_dependency_free_types() -> None:
    env = dict(os.environ, AIWORKHUB_MCP_STDIO_BACKEND="stdlib", PYTHONPATH=str(_SRC))
    script = """
import importlib.util
import inspect
import json
import typing
from aiworkhub import server
assert importlib.util.find_spec("mcp") is None
assert importlib.util.find_spec("pydantic") is None
assert not server._MCP_SDK_AVAILABLE
schemas = {}
for fn in (server.needfix_add, server.needfix_update):
    hints = typing.get_type_hints(fn)
    signature = inspect.signature(fn)
    fields = ("kind", "severity", "status") if fn is server.needfix_add else ("kind", "severity")
    for field in fields:
        if fn is server.needfix_add:
            assert hints[field] is str
            assert signature.parameters[field].default == {"kind": "other", "severity": "medium", "status": "captured"}[field]
        else:
            assert set(typing.get_args(hints[field])) == {str, type(None)}
            assert signature.parameters[field].default is None
    schemas[fn.__name__] = server._stdio_schema_for(fn)
print(json.dumps(schemas))
"""
    result = subprocess.run(
        [sys.executable, "-S", "-c", script], env=env, capture_output=True,
        text=True, timeout=30,
    )
    assert result.returncode == 0, result.stderr
    for name, schema in json.loads(result.stdout).items():
        for field in (("kind", "severity", "status") if name == "needfix_add" else ("kind", "severity")):
            published = schema["properties"][field]
            assert published["type"] == "string"
            assert set(published) <= {"type", "description"}


def test_manager_review_hold_tool_forwards_the_exact_identity(monkeypatch) -> None:
    captured: dict = {}

    class Manager:
        def resolve_review_route_hold(self, **kwargs):
            captured.update(kwargs)
            return {"ok": True, "state": "review_manager_hold_resolved"}

    monkeypatch.setattr(server.process_launcher, "default_manager", lambda: Manager())
    result = server.aiworkhub_manager_review_hold_resolve(
        target_task_id="TARGET", target_request_id="target-request",
        claim_epoch="7", candidate_sha256="b" * 64, lens="correctness",
        attempt_index=2, reviewer_task_id="QUALITY_REVIEW_EXACT",
        reviewer_request_id="review-request-exact",
        decision="retry_existing_attempt",
    )

    assert result == {"ok": True, "state": "review_manager_hold_resolved"}
    assert captured == {
        "target_task_id": "TARGET", "target_request_id": "target-request",
        "claim_epoch": "7", "candidate_sha256": "b" * 64,
        "lens": "correctness", "attempt_index": 2,
        "reviewer_task_id": "QUALITY_REVIEW_EXACT",
        "reviewer_request_id": "review-request-exact",
        "decision": "retry_existing_attempt",
    }


def test_manager_review_finding_dispose_tool_forwards_the_exact_identity(
    monkeypatch,
) -> None:
    captured: dict = {}

    class Manager:
        def dispose_review_finding(self, **kwargs):
            captured.update(kwargs)
            return {"ok": True, "state": "review_finding_disposition_recorded"}

    monkeypatch.setattr(server.process_launcher, "default_manager", lambda: Manager())
    result = server.aiworkhub_manager_review_finding_dispose(
        task_id="TARGET", request_id="target-request",
        reviewer_request_id="review-request-exact",
        finding_id="reviewer:correctness:finding-1", disposition="dismissed",
        counter_evidence="measured: the path is unreachable", reason="false positive",
    )

    assert result == {"ok": True, "state": "review_finding_disposition_recorded"}
    assert captured == {
        "task_id": "TARGET", "request_id": "target-request",
        "reviewer_request_id": "review-request-exact",
        "finding_id": "reviewer:correctness:finding-1", "disposition": "dismissed",
        "counter_evidence": "measured: the path is unreachable",
        "reason": "false positive",
    }


def test_stdlib_backend_can_be_selected_even_when_sdk_is_installed() -> None:
    env = dict(os.environ)
    env["PYTHONPATH"] = str(_SRC)
    env["AIWORKHUB_MCP_STDIO_BACKEND"] = "stdlib"
    completed = subprocess.run(
        [
            sys.executable,
            "-c",
            "from aiworkhub import server; print(server._MCP_SDK_AVAILABLE)",
        ],
        env=env,
        text=True,
        capture_output=True,
        check=True,
        timeout=30,
    )
    assert completed.stdout.strip() == "False"


def test_manager_archive_and_supersede_tools_are_write_gated(monkeypatch) -> None:
    monkeypatch.setattr(server.core, "writes_allowed", lambda: False)
    monkeypatch.setattr(
        server.core,
        "_live_card",
        lambda task_id: ({"task_id": task_id, "topic": "t", "status": "review"}, None),
    )
    writes: list[str] = []
    monkeypatch.setattr(
        server.task_store,
        "archive_task",
        lambda *args, **kwargs: writes.append("archive") or (True, "archived"),
    )

    archive = server.aiworkhub_manager_task_archive("TASK_B891", reason="done")
    supersede = server.aiworkhub_manager_task_supersede("TASK_B891", reason="orphan")

    assert archive["ok"] is False
    assert supersede["ok"] is False
    assert writes == []


def test_manager_archive_and_supersede_use_verified_manager_actor(
    monkeypatch, tmp_path: Path
) -> None:
    calls: list[dict] = []
    expected_calls: list[dict] = []
    monkeypatch.setattr(server.core, "repo_root", lambda: tmp_path)
    monkeypatch.setattr(
        server.core,
        "_live_card",
        lambda task_id: ({"task_id": task_id, "topic": "t", "status": "review"}, None),
    )
    monkeypatch.setattr(server.core, "_canonical_write_gate", lambda *args, **kwargs: None)
    monkeypatch.setattr(server.core, "_reconcile_retained_workspaces", lambda result: result)
    monkeypatch.setattr(server.core, "_rebind_superseded_needfix", lambda *args, **kwargs: None)
    monkeypatch.setattr(server.task_store, "get_task", lambda repo, task_id: None)
    # NF-2026-01121: supersede without a replacement reads the plan for live dependents.
    monkeypatch.setattr(server.core, "_full_cards_for_plan", lambda: [])

    def fake_archive(repo, task_id, *, actor, reason="", operation="", allow_processing=False, superseded_by=""):
        calls.append(
            {
                "repo": repo,
                "task_id": task_id,
                "actor": actor,
                "reason": reason,
                "operation": operation,
                "allow_processing": allow_processing,
                "superseded_by": superseded_by,
            }
        )
        return True, operation

    monkeypatch.setattr(server.task_store, "archive_task", fake_archive)

    for actor in ("claude", "codex"):
        monkeypatch.setattr(server.core, "_verified_manager_actor", lambda: actor)
        archive_task_id = f"TASK_ARCHIVE_{actor.upper()}"
        supersede_task_id = f"TASK_SUPERSEDE_{actor.upper()}"
        assert server.aiworkhub_manager_task_archive(archive_task_id, reason="done")["ok"] is True
        assert server.aiworkhub_manager_task_supersede(supersede_task_id, reason="orphan")["ok"] is True
        expected_calls.extend(
            [
                {
                    "repo": tmp_path,
                    "task_id": archive_task_id,
                    "actor": actor,
                    "reason": "done",
                    "operation": "archived",
                    "allow_processing": False,
                    "superseded_by": "",
                },
                {
                    "repo": tmp_path,
                    "task_id": supersede_task_id,
                    "actor": actor,
                    "reason": "orphan",
                    "operation": "superseded",
                    "allow_processing": True,
                    "superseded_by": "",
                },
            ]
        )

    assert calls == expected_calls


def test_manager_loop_tools_refuse_a_non_manager_route(monkeypatch) -> None:
    monkeypatch.setattr(
        server.core,
        "manager_bootstrap",
        lambda: {"ok": True, "role": "worker_or_unverified_client", "manager_route": {}},
    )
    refusal = {"ok": False, "error": "verified_manager_identity_required"}

    assert server.aiworkhub_manager_loop_start("fake", "model-a") == refusal
    assert server.aiworkhub_manager_loop_ensure() == refusal
    assert server.aiworkhub_manager_loop_continue("mls-aaaa1111bbbb2222") == refusal
    assert server.aiworkhub_manager_loop_new() == refusal
    assert server.aiworkhub_manager_loop_send("hello") == refusal
    assert server.aiworkhub_manager_loop_rotate("because") == refusal
    assert server.aiworkhub_manager_loop_status() == refusal
    assert server.aiworkhub_manager_loop_events("any-session-id") == refusal
    assert server.aiworkhub_manager_loop_close() == refusal
    assert server.aiworkhub_manager_loop_stop() == refusal


def test_manager_loop_tools_forward_to_the_service_with_the_verified_repo_root(
    monkeypatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(
        server.core,
        "manager_bootstrap",
        lambda: {"role": "manager", "repo": str(tmp_path), "manager_route": {"thread_id": "t1"}},
    )
    captured: dict = {}

    def fake_start(repo, backend_id, model):
        captured.update(repo=repo, backend_id=backend_id, model=model)
        return {"ok": True, "session": {"session_id": "s1"}}

    monkeypatch.setattr(server.manager_loop_service, "start", fake_start)
    monkeypatch.setenv("AIWORKHUB_ALLOW_LAUNCH", "1")
    monkeypatch.setattr(server.core, "writes_allowed", lambda: True)

    result = server.aiworkhub_manager_loop_start("fake", "model-a")

    assert result == {"ok": True, "session": {"session_id": "s1"}}
    assert captured == {"repo": tmp_path.resolve(), "backend_id": "fake", "model": "model-a"}


def test_manager_loop_ensure_forwards_to_the_service_with_the_verified_repo_root(
    monkeypatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(
        server.core,
        "manager_bootstrap",
        lambda: {"role": "manager", "repo": str(tmp_path), "manager_route": {"thread_id": "t1"}},
    )
    captured: dict = {}

    def fake_ensure(repo):
        captured.update(repo=repo)
        return {"ok": True, "session": {"session_id": "s9"}, "running": False}

    monkeypatch.setattr(server.manager_loop_service, "ensure", fake_ensure)
    monkeypatch.setenv("AIWORKHUB_ALLOW_LAUNCH", "1")
    monkeypatch.setattr(server.core, "writes_allowed", lambda: True)

    result = server.aiworkhub_manager_loop_ensure()

    assert result == {"ok": True, "session": {"session_id": "s9"}, "running": False}
    assert captured == {"repo": tmp_path.resolve()}


def test_manager_loop_send_forwards_the_picker_route_to_the_service(
    monkeypatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(
        server.core,
        "manager_bootstrap",
        lambda: {"role": "manager", "repo": str(tmp_path), "manager_route": {"thread_id": "t1"}},
    )
    captured: dict = {}

    def fake_send(repo, text, backend_id=None, model=None, reasoning=None, *, client_id=None):
        captured.update(
            repo=repo, text=text, backend_id=backend_id, model=model, reasoning=reasoning,
            client_id=client_id,
        )
        return {"ok": True}

    monkeypatch.setattr(server.manager_loop_service, "send", fake_send)
    monkeypatch.setenv("AIWORKHUB_ALLOW_LAUNCH", "1")
    monkeypatch.setattr(server.core, "writes_allowed", lambda: True)

    assert server.aiworkhub_manager_loop_send(
        "hi", "codex_cli", "gpt-x", "high", client_id="echo-1"
    ) == {"ok": True}
    assert captured == {
        "repo": tmp_path.resolve(), "text": "hi", "backend_id": "codex_cli", "model": "gpt-x",
        "reasoning": "high", "client_id": "echo-1",
    }
    assert server.aiworkhub_manager_loop_send("hi") == {"ok": True}
    assert captured["backend_id"] is None and captured["model"] is None
    assert captured["reasoning"] is None
    assert captured["client_id"] == ""

def test_manager_loop_tools_refuse_a_manager_route_with_no_session_identity(monkeypatch) -> None:
    monkeypatch.setattr(
        server.core,
        "manager_bootstrap",
        lambda: {"ok": True, "role": "manager", "manager_route": None},
    )
    missing_route_refusal = {"ok": False, "error": "verified_manager_identity_required"}

    assert server.aiworkhub_manager_loop_start("fake", "model-a") == missing_route_refusal
    assert server.aiworkhub_manager_loop_ensure() == missing_route_refusal
    assert server.aiworkhub_manager_loop_continue("mls-aaaa1111bbbb2222") == missing_route_refusal
    assert server.aiworkhub_manager_loop_new() == missing_route_refusal
    assert server.aiworkhub_manager_loop_send("hello") == missing_route_refusal
    assert server.aiworkhub_manager_loop_rotate("because") == missing_route_refusal
    assert server.aiworkhub_manager_loop_status() == missing_route_refusal
    assert server.aiworkhub_manager_loop_events("any-session-id") == missing_route_refusal
    assert server.aiworkhub_manager_loop_close() == missing_route_refusal
    assert server.aiworkhub_manager_loop_stop() == missing_route_refusal

    monkeypatch.setattr(
        server.core,
        "manager_bootstrap",
        lambda: {"ok": True, "role": "manager", "manager_route": {}},
    )
    no_identity_refusal = {"ok": False, "error": "manager_session_identity_missing"}

    assert server.aiworkhub_manager_loop_start("fake", "model-a") == no_identity_refusal
    assert server.aiworkhub_manager_loop_ensure() == no_identity_refusal
    assert server.aiworkhub_manager_loop_continue("mls-aaaa1111bbbb2222") == no_identity_refusal
    assert server.aiworkhub_manager_loop_new() == no_identity_refusal
    assert server.aiworkhub_manager_loop_send("hello") == no_identity_refusal
    assert server.aiworkhub_manager_loop_rotate("because") == no_identity_refusal
    assert server.aiworkhub_manager_loop_status() == no_identity_refusal
    assert server.aiworkhub_manager_loop_events("any-session-id") == no_identity_refusal
    assert server.aiworkhub_manager_loop_close() == no_identity_refusal
    assert server.aiworkhub_manager_loop_stop() == no_identity_refusal


def test_fallback_stdio_writer_is_binary_utf8_and_transport_safe() -> None:
    """Exercise the real fallback writer without replacing live modules."""
    import uuid

    package_path = _SRC / "aiworkhub"
    server_path = package_path / "server.py"
    package_name = f"_test_aiworkhub_{uuid.uuid4().hex}"
    module_name = f"{package_name}.server"
    original_import = builtins.__import__
    saved_stderr = sys.stderr

    def selective_import(name, globals=None, locals=None, fromlist=(), level=0):
        if name == "mcp.server.fastmcp" or name.startswith("mcp.server.fastmcp."):
            raise ModuleNotFoundError(f"No module named '{name}'")
        return original_import(name, globals, locals, fromlist, level)

    try:
        builtins.__import__ = selective_import
        package_spec = importlib.util.spec_from_file_location(
            package_name,
            package_path / "__init__.py",
            submodule_search_locations=[str(package_path)],
        )
        assert package_spec is not None and package_spec.loader is not None
        package = importlib.util.module_from_spec(package_spec)
        sys.modules[package_name] = package
        package_spec.loader.exec_module(package)

        spec = importlib.util.spec_from_file_location(module_name, server_path)
        assert spec is not None and spec.loader is not None
        module = importlib.util.module_from_spec(spec)
        sys.modules[module_name] = module
        spec.loader.exec_module(module)

        georgian_message = {
            "jsonrpc": "2.0",
            "id": 1,
            "result": {"text": "გამარჯობა →"},
        }
        stream = io.BytesIO()
        module._stdio_write_message(stream, georgian_message)
        emitted = stream.getvalue()
        assert emitted.endswith(b"\n")
        assert emitted.count(b"\n") == 1
        assert json.loads(emitted.decode("utf-8")) == georgian_message

        ascii_message = {
            "jsonrpc": "2.0",
            "id": 2,
            "result": {"text": "hello world"},
        }
        expected_ascii = (
            json.dumps(ascii_message, ensure_ascii=False, default=str).encode("utf-8")
            + b"\n"
        )
        ascii_stream = io.BytesIO()
        module._stdio_write_message(ascii_stream, ascii_message)
        assert ascii_stream.getvalue() == expected_ascii

        class BrokenStream:
            def write(self, _data):
                raise BrokenPipeError()

            def flush(self):
                return None

        stderr = io.StringIO()
        sys.stderr = stderr
        try:
            module._stdio_write_message(
                BrokenStream(),
                {"jsonrpc": "2.0", "id": 3, "result": {}},
            )
            raise AssertionError("expected _StdioTransportClosed")
        except module._StdioTransportClosed as exc:
            assert exc.code == 0

        record = json.loads(stderr.getvalue().strip())
        assert record == {
            "component": "aiworkhub.mcp_stdio",
            "event": "transport_closed",
            "request_id": 3,
            "error_type": "BrokenPipeError",
        }
    finally:
        builtins.__import__ = original_import
        sys.stderr = saved_stderr
        for name in list(sys.modules):
            if name == package_name or name.startswith(f"{package_name}."):
                sys.modules.pop(name, None)


def test_sdlc_metrics_tool_is_read_only_forwarder(monkeypatch, tmp_path: Path) -> None:
    class Readiness:
        ready = True
        reason = "ready"
        repo_id = "repo-one"

    monkeypatch.setattr(server.core, "repo_root", lambda: tmp_path)
    monkeypatch.setattr(server.task_store, "storage_readiness", lambda root: Readiness())
    monkeypatch.setattr(
        server.sdlc_outcome_metrics,
        "read_repository_metrics",
        lambda root, *, repository_id, limit: {
            "readonly": True,
            "root": root,
            "repository_id": repository_id,
            "limit": limit,
        },
    )
    assert server.aiworkhub_manager_sdlc_outcome_metrics(17) == {
        "readonly": True,
        "root": tmp_path,
        "repository_id": "repo-one",
        "limit": 17,
    }


def test_needfix_caused_by_verifies_real_canonical_accepted_task(
    monkeypatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("AIWORKHUB_ALLOW_WRITES", "1")
    db_path = tmp_path / "task.sqlite"
    conn = sqlite3.connect(db_path)
    conn.executescript(server.task_store.SCHEMA)
    changed = tmp_path / "fixed.txt"
    changed.write_text("fixed", encoding="utf-8")
    changed_digest = hashlib.sha256(changed.read_bytes()).hexdigest()
    manifest = {"request_id": "request-real"}
    card = {
        "task_id": "TASK-REAL",
        "runner": "codex",
        "topic": "metrics",
        "claim_epoch": 1,
        "terminal_review": {
            "substatus": "review_ready",
            "evidence": {
                "request_identity": {"request_id": "request-real"},
                "changed_paths": ["fixed.txt"],
                "changed_path_hashes": {"fixed.txt": changed_digest},
                "attempt_artifact_manifest": manifest,
                "workspace": {"base_oid": "base"},
            },
        },
    }
    conn.execute(
        "INSERT INTO tasks (task_id, runner, topic, status, worker_status, card_json, "
        "created_at, updated_at, claimed_by) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            "TASK-REAL", "codex", "metrics", "review", "review",
            json.dumps(card), "now", "now", "codex",
        ),
    )
    conn.commit()
    conn.close()

    readiness = server.task_store.StorageReadiness(True, "ready", "repo-one", str(db_path))
    monkeypatch.setattr(server.core, "repo_root", lambda: tmp_path)
    monkeypatch.setattr(server.task_store, "_require_ready", lambda repo: (readiness, db_path))
    monkeypatch.setattr(server.task_store, "storage_readiness", lambda repo: readiness)
    unsigned = {
        "schema_id": server.task_engine.ACCEPTED_OUTCOME_RECEIPT_SCHEMA,
        "task_id": "TASK-REAL",
        "request_id": "request-real",
        "claim_epoch": 1,
        "base_oid": "base",
        "promoted_paths": ["fixed.txt"],
        "changed_path_hashes": {"fixed.txt": changed_digest},
        "attempt_artifact_manifest_id": server.task_engine._canonical_json_hash(manifest),
        "repository_revision": "sha256:" + server.task_engine._canonical_json_hash({
            "base_oid": "base", "changed_path_hashes": {"fixed.txt": changed_digest}
        }),
    }
    receipt = {
        **unsigned,
        "receipt_id": "sha256:" + server.task_engine._canonical_json_hash(unsigned),
    }
    accepted = server.task_engine.accept_review(
        tmp_path,
        "TASK-REAL",
        runner="codex",
        topic="metrics",
        request_id="request-real",
        evidence={},
        accepted_outcome_receipt=receipt,
    )
    assert accepted["ok"] is True

    result = server.needfix_add(
        title="escaped defect",
        description="found after canonical acceptance",
        caused_by={
            "schema_id": server.needfix_store.CAUSED_BY_SCHEMA_ID,
            "repository_id": "repo-one",
            "task_id": "TASK-REAL",
            "request_id": "request-real",
            "accepted_outcome_receipt": receipt,
        },
    )
    assert result["ok"] is True
    stored = server.needfix_store.get_needfix(tmp_path, result["id"])
    assert stored["caused_by"]["accepted_outcome_receipt"] == receipt
