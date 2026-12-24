"""NF-2026-02495: publish a runtime generation from canonical HEAD without a release cut."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parents[1]
_SRC = _ROOT / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from aiworkhub import runtime_generation, runtime_publish  # noqa: E402

_OLD = "0.1.0-old"
_VERSION = "9.9.1"
_CURRENT_KEYS = {"schema_id", "version", "fingerprint", "generation", "runtime_dir", "updated_at"}
_GIT_SCRUB = ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_COMMON_DIR", "GIT_OBJECT_DIRECTORY")


def _git(repo: Path, *args: str) -> bytes:
    env = {key: value for key, value in os.environ.items() if key not in _GIT_SCRUB}
    completed = subprocess.run(
        [
            "git", "-C", str(repo),
            "-c", "user.name=nf02495", "-c", "user.email=nf02495@example.invalid",
            "-c", "commit.gpgsign=false", "-c", "core.autocrlf=false",
            *args,
        ],
        # git resolves its own cwd before -C; a sandboxed inherited cwd may be unreadable.
        cwd=str(repo), env=env, capture_output=True, check=False,
    )
    assert completed.returncode == 0, completed.stderr.decode("utf-8", "replace")[-2000:]
    return completed.stdout


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(text.encode("utf-8"))


def _repo(tmp_path: Path, server_body: str = "def main():\n    return 0\n") -> Path:
    repo = tmp_path / "canonical"
    repo.mkdir()
    _git(repo, "init", "-q")
    _write(repo / "src" / "aiworkhub" / "__init__.py", f'__version__ = "{_VERSION}"\n')
    _write(repo / "src" / "aiworkhub" / "server.py", server_body)
    _write(repo / "src" / "aiworkhub" / "sub" / "helper.py", "VALUE = 'head'\n")
    _write(repo / "README.md", "outside the package\n")
    _git(repo, "add", "--", "src", "README.md")
    _git(repo, "commit", "-q", "-m", "seed")
    return repo


def _head(repo: Path) -> str:
    return _git(repo, "rev-parse", "HEAD").decode("ascii").strip()


def _install(storage: Path) -> Path:
    """An installed generation _OLD with current.json naming it; returns its module path."""

    runtime = storage / "runtime" / "generations" / _OLD / "runtime"
    _write(runtime / "aiworkhub" / "__init__.py", '__version__ = "0.1.0"\n')
    _write(runtime / "aiworkhub" / "server.py", "def main():\n    return 0\n")
    _write(runtime / "aiworkhub" / "runtime_generation.py", "")
    _write(runtime / "packaged_sibling.txt", "shipped beside the package\n")
    _write(storage / "runtime" / "generations" / _OLD / "manifest.json", json.dumps({
        "schema_id": runtime_generation.CURRENT_SCHEMA_ID, "version": "0.1.0", "fingerprint": "f-old",
    }))
    _write(storage / "runtime" / "current.json", json.dumps({
        "schema_id": runtime_generation.CURRENT_SCHEMA_ID,
        "version": "0.1.0",
        "fingerprint": "f-old",
        "generation": _OLD,
        "runtime_dir": str(runtime),
        "updated_at": "2026-12-01T00:00:00.000Z",
    }, indent=2) + "\n")
    return runtime / "aiworkhub" / "runtime_generation.py"


def _generation_names(storage: Path) -> list[str]:
    return sorted(path.name for path in (storage / "runtime" / "generations").iterdir())


def _tracked(repo: Path) -> list[str]:
    raw = _git(repo, "ls-tree", "-r", "-z", "--name-only", "HEAD", "--", "src/aiworkhub")
    return sorted(name for name in raw.decode("utf-8").split("\0") if name)


def test_publish_builds_new_generation_from_head_bytes_not_the_dirty_worktree(tmp_path):
    storage = tmp_path / "gs"
    old_module = _install(storage)
    repo = _repo(tmp_path)
    head = _head(repo)
    # Dirty worktree: a modified tracked file and an untracked one must not be published.
    with open(repo / "src" / "aiworkhub" / "server.py", "ab") as stream:
        stream.write(b"DIRTY_NF02495 = 1\n")
    _write(repo / "src" / "aiworkhub" / "untracked_nf02495.py", "UNTRACKED = 1\n")

    reply = runtime_publish.publish(repo, own_path=old_module, python=sys.executable)

    assert reply["ok"] is True, reply
    assert reply["schema_id"] == runtime_publish.RECEIPT_SCHEMA_ID
    generation = f"{_VERSION}-{head[:12]}-dev"
    assert reply["generation"] == generation
    assert reply["previous_generation"] == _OLD
    assert reply["head_commit"] == head
    assert reply["reused_generation"] is False
    runtime = storage / "runtime" / "generations" / generation / "runtime"
    package = runtime / "aiworkhub"
    published = sorted(
        "src/" + path.relative_to(runtime).as_posix() for path in package.rglob("*") if path.is_file()
    )
    assert published == _tracked(repo)
    for name in published:
        assert (runtime / name[len("src/"):]).read_bytes() == _git(repo, "cat-file", "blob", f"HEAD:{name}")
    assert b"DIRTY_NF02495" not in (package / "server.py").read_bytes()
    assert not (package / "untracked_nf02495.py").exists()
    assert not (runtime / "README.md").exists()
    # Everything the packaged runtime shipped beside the package is carried over.
    assert (runtime / "packaged_sibling.txt").read_text(encoding="utf-8") == "shipped beside the package\n"
    assert reply["copied_runtime_entries"] == ["packaged_sibling.txt"]

    record = json.loads((storage / "runtime" / "current.json").read_text(encoding="utf-8"))
    assert set(record) == _CURRENT_KEYS
    assert record["schema_id"] == runtime_generation.CURRENT_SCHEMA_ID == "aiworkhub.stable_runtime.v1"
    assert record["generation"] == generation
    assert Path(record["runtime_dir"]).resolve() == runtime.resolve()
    assert record["version"] == _VERSION
    assert record["fingerprint"] == reply["fingerprint"] == runtime_publish.tree_fingerprint(runtime)
    manifest = json.loads((runtime.parent / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["schema_id"] == runtime_generation.CURRENT_SCHEMA_ID
    assert manifest["fingerprint"] == reply["fingerprint"]
    assert manifest["head_commit"] == head
    # No staging leftovers and the old generation is never touched.
    assert _generation_names(storage) == sorted([_OLD, generation])
    assert (storage / "runtime" / "generations" / _OLD / "runtime" / "aiworkhub" / "server.py").is_file()
    assert not list((storage / "runtime").glob("current.json.*.tmp"))
    assert runtime_generation.current_generation(old_module) == generation


def test_status_after_publish_reports_new_current_and_old_superseded(tmp_path, monkeypatch):
    monkeypatch.delenv("AIWORKHUB_MCP_SUPERVISED", raising=False)
    monkeypatch.setattr(sys, "argv", ["pytest"])
    storage = tmp_path / "gs"
    old_module = _install(storage)
    repo = _repo(tmp_path)
    before = runtime_generation.status(old_module, repo)
    # ``source_lag`` (NF-2026-03015) is measured against the test's own repo; only its shape is pinned.
    assert before.pop("source_lag")["count"] > 0
    assert before == {"serving": _OLD, "current": _OLD, "stale": False}

    reply = runtime_publish.publish(repo, own_path=old_module, python=sys.executable)
    assert reply["ok"] is True, reply
    generation = reply["generation"]

    old = runtime_generation.status(old_module, repo)
    assert {key: old[key] for key in ("serving", "current", "stale")} == {
        "serving": _OLD, "current": generation, "stale": True,
    }
    assert runtime_generation.superseded(old_module) is True
    new_module = Path(reply["runtime_dir"]) / "aiworkhub" / "runtime_generation.py"
    assert runtime_generation.status(new_module, repo) == {  # just published: no source_lag
        "serving": generation, "current": generation, "stale": False,
    }
    assert runtime_generation.superseded(new_module) is False


def test_republishing_the_same_head_reuses_the_immutable_generation(tmp_path):
    storage = tmp_path / "gs"
    old_module = _install(storage)
    repo = _repo(tmp_path)
    first = runtime_publish.publish(repo, own_path=old_module, python=sys.executable)
    assert first["ok"] is True, first
    second = runtime_publish.publish(repo, own_path=old_module, python=sys.executable)
    assert second["ok"] is True, second
    assert second["generation"] == first["generation"]
    assert second["previous_generation"] == first["generation"]
    assert second["reused_generation"] is True
    assert second["fingerprint"] == first["fingerprint"]
    assert _generation_names(storage) == sorted([_OLD, first["generation"]])


def test_smoke_failure_leaves_current_json_byte_identical_and_names_the_error(tmp_path):
    storage = tmp_path / "gs"
    old_module = _install(storage)
    repo = _repo(tmp_path, server_body="raise RuntimeError('boom-nf02495')\n")
    current = storage / "runtime" / "current.json"
    before = current.read_bytes()

    reply = runtime_publish.publish(repo, own_path=old_module, python=sys.executable)

    assert reply["ok"] is False, reply
    assert reply["error"] == "runtime_publish_smoke_failed"
    assert "boom-nf02495" in reply["detail"]
    assert current.read_bytes() == before
    assert runtime_generation.current_generation(old_module) == _OLD
    # The new generation is never served: no generation directory, no staging leftovers.
    assert _generation_names(storage) == [_OLD]
    assert not list((storage / "runtime").glob("current.json.*.tmp"))


def test_smoke_refuses_a_server_without_a_callable_main(tmp_path):
    storage = tmp_path / "gs"
    old_module = _install(storage)
    repo = _repo(tmp_path, server_body="main = None\n")
    before = (storage / "runtime" / "current.json").read_bytes()

    reply = runtime_publish.publish(repo, own_path=old_module, python=sys.executable)

    assert reply["ok"] is False and reply["error"] == "runtime_publish_smoke_failed", reply
    assert "not callable" in reply["detail"]
    assert (storage / "runtime" / "current.json").read_bytes() == before
    assert _generation_names(storage) == [_OLD]


def test_dev_checkout_is_refused_by_name(tmp_path):
    # Refused before any git call: the repo is never read, so a plain directory suffices.
    repo = tmp_path / "canonical"
    repo.mkdir()
    dev = tmp_path / "checkout" / "src" / "aiworkhub" / "runtime_generation.py"
    reply = runtime_publish.publish(repo, own_path=dev, python=sys.executable)
    assert reply["ok"] is False
    assert reply["error"] == "runtime_publish_refused_dev_checkout"
    # This test process imports aiworkhub from a checkout too: the default own_path is refused.
    default = runtime_publish.publish(repo, python=sys.executable)
    assert default["error"] == "runtime_publish_refused_dev_checkout"


def test_unreadable_current_json_is_refused_and_left_untouched(tmp_path):
    storage = tmp_path / "gs"
    old_module = _install(storage)
    # Refused before any git call: the repo is never read.
    repo = tmp_path / "canonical"
    repo.mkdir()
    current = storage / "runtime" / "current.json"
    current.write_bytes(b"{not json")

    reply = runtime_publish.publish(repo, own_path=old_module, python=sys.executable)

    assert reply["ok"] is False and reply["error"] == "runtime_publish_current_unreadable", reply
    assert current.read_bytes() == b"{not json"
    assert _generation_names(storage) == [_OLD]


@pytest.fixture()
def server_module():
    from aiworkhub import server

    return server


_SERVED = {"serving": "9.9.1-abc1234-dev", "current": "9.9.1-abc1234-dev", "stale": False}


def test_launch_and_finalize_receipts_carry_runtime_generation(server_module, monkeypatch):
    server = server_module

    class _FakeManager:
        repo = _ROOT

        def launch(self, **kwargs):
            return {"ok": True, "state": "launched", "task_id": kwargs["task_id"]}

    monkeypatch.setattr(runtime_generation, "status", lambda: dict(_SERVED))
    monkeypatch.setattr(server.core, "scrub_coordinator_capability_from_environment", lambda: None)
    monkeypatch.setattr(server.process_launcher, "default_manager", lambda: _FakeManager())
    launched = server._launch_task_internal(task_id="T-NF02495")
    assert launched["ok"] is True
    assert launched["runtime_generation"] == _SERVED
    assert {"serving", "current", "stale"} <= set(launched["runtime_generation"])

    monkeypatch.setattr(server.core, "mark_done", lambda task_id: {"ok": False, "error": "fake_nf02495"})
    finalized = server.aiworkhub_task_mark_done("T-NF02495")
    assert finalized["error"] == "fake_nf02495"
    assert finalized["runtime_generation"] == _SERVED


def test_dev_checkout_reply_is_returned_unchanged(server_module, monkeypatch):
    monkeypatch.setattr(runtime_generation, "status", lambda: {"serving": "", "current": "", "stale": False})
    assert server_module._with_runtime_generation({"ok": True}) == {"ok": True}


def test_published_generation_is_stamped_on_the_reply(server_module, monkeypatch):
    monkeypatch.setattr(runtime_generation, "status", lambda: {"serving": "g1", "current": "", "stale": False})
    stamped = server_module._with_runtime_generation({"ok": True})
    assert stamped == {"ok": True, "runtime_generation": {"serving": "g1", "current": "", "stale": False}}


def test_publish_tool_is_registered_manager_callable_and_write_gated(server_module, monkeypatch):
    server = server_module
    from aiworkhub import mcp_tool_metadata

    assert mcp_tool_metadata.MCP_TOOL_PROFILES["aiworkhub_manager_runtime_publish"] == {"manager": "callable"}
    called = []
    monkeypatch.setattr(
        server.manager_ai_tools, "_write_invoke",
        lambda call, **kwargs: called.append(kwargs) or {"ok": False, "error": "write_gate_closed"},
    )
    reply = server.aiworkhub_manager_runtime_publish()
    assert reply == {"ok": False, "error": "write_gate_closed"}
    assert called == [{"topic": "runtime_publish"}]


@pytest.mark.parametrize("name", [r"src/aiworkhub/..\..\evil.py", "src/aiworkhub/C:evil.py"])
def test_tree_entry_that_escapes_on_windows_is_refused(monkeypatch, name):
    record = b"100644 blob " + b"a" * 40 + b"      12\t" + name.encode("utf-8") + b"\0"
    monkeypatch.setattr(runtime_publish, "_git", lambda *args, **kwargs: record)
    with pytest.raises(runtime_publish.RuntimePublishError) as caught:
        runtime_publish._head_tree(Path("."), "a" * 40)
    assert caught.value.error == "runtime_publish_unsupported_entry"
