"""NF-2026-00851: launch identity override refusal, and the 4096-character tool description limit.

(1) A caller-supplied ``topic``/``runner`` that is malformed or differs from the card is refused with
``launch_identity_mismatch`` naming the card's values BEFORE a request id is reserved or any launch or
launch-blocker work starts.  (2) MCP clients truncate a tool description over 4096 characters, so every
registered tool's listed description (measured in the same child-process listings as NF-2026-02138) must fit.
"""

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

from aiworkhub import core, process_launcher, server, server_ext3, task_store  # noqa: E402

_PAYLOAD_PREFIX = "NF00851_PAYLOAD="
# The stdio dispatcher answers tools/list exactly as a client receives it (the NF-2026-02138 lister's path).
_LIST_CHILD = r"""
try:
    import sitecustomize  # noqa: F401 - -S skips site; the AppContainer lane shim must still load
except ImportError:
    pass
import json
from aiworkhub import server

assert not server._MCP_SDK_AVAILABLE
tools = server._stdio_dispatch("AIWorkHub MCP", server.mcp._tools, "tools/list", None, "", 1)["tools"]
print(PREFIX + json.dumps([{"name": t["name"], "description": t.get("description") or ""} for t in tools]))
"""

_TASK_ID = "needfix-NF-2026-00851-probe"
_CARD_RUNNER = "claude_sonnet-5"
_CARD_TOPIC = "tool_surface"
_BAD_TOPIC = "High-ROI mechanical automation wave"
MCP_DESCRIPTION_LIMIT = 4096


class _SpyManager:
    """Any attribute access on the launcher manager is a launch-side effect: it is recorded."""

    def __init__(self) -> None:
        self.calls: list[str] = []

    def __getattr__(self, name: str):
        def record(*args, **kwargs):
            self.calls.append(name)
            return {"ok": True}

        return record


@pytest.fixture
def spy(monkeypatch, tmp_path) -> _SpyManager:
    manager = _SpyManager()
    monkeypatch.setattr(process_launcher, "default_manager", lambda: manager)
    monkeypatch.setattr(core, "repo_root", lambda: tmp_path)
    monkeypatch.setattr(
        task_store, "get_task",
        lambda _repo, task_id: {"task_id": task_id, "runner": _CARD_RUNNER, "topic": _CARD_TOPIC},
    )
    return manager


@pytest.mark.parametrize(
    ("kwargs", "field", "reason"),
    [
        ({"topic": _BAD_TOPIC}, "topic", "invalid_characters"),
        ({"topic": _CARD_TOPIC + " "}, "topic", "invalid_characters"),
        ({"topic": "   "}, "topic", "invalid_characters"),
        ({"runner": "claude sonnet"}, "runner", "invalid_characters"),
        ({"topic": "other_topic"}, "topic", "differs_from_card"),
        ({"runner": "codex_gpt-5"}, "runner", "differs_from_card"),
    ],
)
def test_launch_refuses_malformed_or_differing_identity_before_any_launch_work(spy, kwargs, field, reason):
    reply = server.aiworkhub_agent_launch_task(task_id=_TASK_ID, **kwargs)

    assert reply["ok"] is False
    assert reply["error"] == "launch_identity_mismatch"
    assert reply["state"] == "refused"
    assert reply["field"] == field
    assert reply["reason"] == reason
    assert reply["card_runner"] == _CARD_RUNNER
    assert reply["card_topic"] == _CARD_TOPIC
    # No request id reserved, no launch, no launch-blocker record: the manager was never touched.
    assert spy.calls == []
    assert "launch_blocker_record_failed" not in str(reply)


def test_internal_launch_path_applies_the_same_refusal(spy):
    reply = server._launch_task_internal(task_id=_TASK_ID, topic=_BAD_TOPIC)

    assert reply["error"] == "launch_identity_mismatch"
    assert spy.calls == []


@pytest.mark.parametrize(
    "kwargs",
    [{}, {"runner": None, "topic": None}, {"runner": "", "topic": ""},
     {"runner": _CARD_RUNNER, "topic": _CARD_TOPIC}],
)
def test_omitted_or_matching_identity_is_not_refused(spy, kwargs):
    assert server_ext3.launch_identity_refusal(_TASK_ID, kwargs.get("runner"), kwargs.get("topic")) is None


def test_unreadable_card_still_refuses_a_malformed_value(monkeypatch, tmp_path):
    monkeypatch.setattr(core, "repo_root", lambda: tmp_path)
    monkeypatch.setattr(task_store, "get_task", lambda *_a, **_k: None)

    refusal = server_ext3.launch_identity_refusal(_TASK_ID, None, _BAD_TOPIC)

    assert refusal is not None and refusal["reason"] == "invalid_characters"
    assert server_ext3.launch_identity_refusal(_TASK_ID, None, "other_topic") is None


def _list_descriptions(repo_root: Path) -> dict[str, str]:
    """Every registered tool's listed description, from a child process on the ``all`` surface."""

    inherited = [p for p in os.environ.get("PYTHONPATH", "").split(os.pathsep) if p]
    inherited = [p for p in inherited if not (Path(p, "mcp").is_dir() or Path(p, "pydantic").is_dir())]
    env = dict(
        os.environ,
        AIWORKHUB_MCP_STDIO_BACKEND="stdlib",
        AIWORKHUB_REPO_ROOT=str(repo_root),
        AIWORKHUB_REPO=str(repo_root),
        AIWORKHUB_ALLOW_WRITES="1",
        AIWORKHUB_MCP_SURFACE="all",
        PYTHONPATH=os.pathsep.join([str(_SRC), *inherited]),
    )
    script = f"PREFIX = {_PAYLOAD_PREFIX!r}\n{_LIST_CHILD}"
    completed = subprocess.run(
        [sys.executable, "-S", "-c", script], env=env, capture_output=True, text=True, timeout=180,
    )
    assert completed.returncode == 0, completed.stderr[-4000:]
    lines = completed.stdout.splitlines()
    assert len(lines) == 1 and lines[0].startswith(_PAYLOAD_PREFIX), completed.stdout[-2000:]
    return {entry["name"]: entry["description"] for entry in json.loads(lines[0][len(_PAYLOAD_PREFIX):])}


def test_every_registered_tool_description_fits_the_client_limit(tmp_path):
    assert task_store.initialize_repository(tmp_path)["ok"]
    descriptions = _list_descriptions(tmp_path)

    assert descriptions, "no tools were listed"
    over = {name: len(text) for name, text in sorted(descriptions.items()) if len(text) >= MCP_DESCRIPTION_LIMIT}
    assert not over, f"descriptions at or over {MCP_DESCRIPTION_LIMIT} characters (name: length): {over}"
