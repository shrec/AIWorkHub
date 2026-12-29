"""NF-2026-03361: the managed hook commands start isolated and reuse a bytecode cache.

``python -c`` put the working directory first on ``sys.path``, so a project with
its own ``json.py``, ``shlex.py`` or ``sqlite3.py`` broke the hook, and
``runpy.run_path`` compiled the 4 000-line script on every guarded tool call.
Every test below runs the REAL command text of ``provider_tool_guards`` in a
subprocess, with this interpreter as its ``python``.
"""

from __future__ import annotations

import json
import marshal
import os
import shlex
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any, Callable

import pytest

_SRC = Path(__file__).resolve().parents[1] / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from aiworkhub import provider_tool_guards as guards  # noqa: E402
from aiworkhub import runtime_adapters  # noqa: E402

REPO_ROOT = Path(__file__).resolve().parents[1]
HOOK_SOURCE = _SRC / "aiworkhub" / "tool_guard_hook.py"
HOOK_PARTS = (".claude", "hooks", "aiworkhub_tool_guard.py")
SHADOWS = ("json", "shlex", "sqlite3")
MCP_TRANSCRIPT_LINE = (
    b'{"type":"assistant","message":{"content":[{"type":"tool_use",'
    b'"name":"mcp__AIWorkHub__aiworkhub_manager_source_graph_query"}]}}\n'
)
# The command text before this card, as the tracked settings of an old checkout carry it.
OLD_PRETOOL_COMMAND = (
    'python -c "import os,runpy,sys;p=os.path.join(os.environ.get(\'CLAUDE_PROJECT_DIR\')'
    " or os.getcwd(),'.claude','hooks','aiworkhub_tool_guard.py');"
    "os.path.isfile(p) and runpy.run_path(p,run_name='__main__')\""
)
FAKE_HOOK = """\
import json, sys
print(json.dumps({
    "name": __name__,
    "argv": sys.argv[1:],
    "path": sys.path,
    "prefix": sys.pycache_prefix,
    "dont_write": sys.dont_write_bytecode,
}))
sys.exit(2 if "--watch-wake" in sys.argv[1:] else 0)
"""


def _pretool_payload(root: Path) -> bytes:
    return json.dumps({
        "session_id": "session-1",
        "transcript_path": str(root.parent / "transcript.jsonl"),
        "cwd": str(root),
        "hook_event_name": "PreToolUse",
        "tool_name": "Bash",
        "tool_input": {"command": "rg foo"},
    }).encode("utf-8")


def _session_payload(root: Path) -> bytes:
    return b'{"session_id": "s", "cwd": "."}'


# (id, command, flag the script receives, payload builder)
COMMANDS: list[tuple[str, str, str | None, Callable[[Path], bytes]]] = [
    ("pretool", guards.CLAUDE_TOOL_GUARD_COMMAND, None, _pretool_payload),
    ("reminder", guards.CLAUDE_TOOL_GUARD_REMINDER_COMMAND, "--reminder", _session_payload),
    ("stop", guards.CLAUDE_TOOL_GUARD_STOP_COMMAND, "--stop", _session_payload),
    ("precompact", guards.CLAUDE_TOOL_GUARD_PRECOMPACT_COMMAND, "--precompact", _session_payload),
    ("watch-wake", guards.CLAUDE_TOOL_GUARD_WATCH_WAKE_COMMAND, "--watch-wake", _session_payload),
]
_IDS = [row[0] for row in COMMANDS]


def _project(base: Path, *, runtime: bool = True, hook: str | None = "real") -> Path:
    """A project root: indexed-looking source, an empty queue file and the hook copy."""

    root = base / "repo"
    (root / "src").mkdir(parents=True)
    (root / "src" / "x.py").write_bytes(b"foo = 1\n")
    (root / ".aiworkhub" / "tasking").mkdir(parents=True)
    (root / ".aiworkhub" / "tasking" / "task_queue.sqlite").write_bytes(b"")
    if runtime:
        (root / ".aiworkhub" / "runtime").mkdir()
    (base / "transcript.jsonl").write_bytes(MCP_TRANSCRIPT_LINE)
    if hook is not None:
        script = root.joinpath(*HOOK_PARTS)
        script.parent.mkdir(parents=True)
        script.write_bytes(HOOK_SOURCE.read_bytes() if hook == "real" else hook.encode("utf-8"))
    return root.resolve()


def _shadow(root: Path) -> None:
    for name in SHADOWS:
        (root / f"{name}.py").write_text(
            "raise RuntimeError('a project module shadows the standard library')\n",
            encoding="utf-8",
        )


def _argv(command: str) -> list[str]:
    argv = shlex.split(command)
    assert argv[:3] == ["python", "-I", "-c"], argv
    return [sys.executable, *argv[1:]]


def _run(command: str, root: Path, stdin: bytes) -> subprocess.CompletedProcess[bytes]:
    env = {**os.environ, "CLAUDE_PROJECT_DIR": str(root)}
    return subprocess.run(
        _argv(command), input=stdin, capture_output=True, cwd=root, env=env, timeout=120, check=False
    )


def _tree(root: Path) -> list[tuple[str, int]]:
    return sorted(
        (path.relative_to(root).as_posix(), path.stat().st_size if path.is_file() else -1)
        for path in root.rglob("*")
    )


def _bytecode(root: Path) -> list[str]:
    return sorted(
        path.relative_to(root).as_posix()
        for path in root.rglob("*")
        if path.name == "__pycache__" or path.suffix == ".pyc"
    )


@pytest.mark.parametrize(("name", "command", "flag", "payload"), COMMANDS, ids=_IDS)
def test_project_modules_named_like_the_standard_library_change_nothing(
    tmp_path: Path, name: str, command: str, flag: str | None, payload: Callable[[Path], bytes]
) -> None:
    root = _project(tmp_path)
    plain = _run(command, root, payload(root))
    assert plain.returncode == 0, plain.stderr
    _shadow(root)

    shadowed = _run(command, root, payload(root))

    assert b"Traceback" not in shadowed.stderr, shadowed.stderr
    assert (shadowed.returncode, shadowed.stdout) == (plain.returncode, plain.stdout)
    if name == "pretool":
        assert b'"permissionDecision": "deny"' in shadowed.stdout or b"deny" in shadowed.stdout


def test_the_second_pretool_run_compiles_nothing(tmp_path: Path) -> None:
    root = _project(tmp_path)
    cache = root / ".aiworkhub" / "runtime" / "pycache"
    payload = _pretool_payload(root)

    first = _run(guards.CLAUDE_TOOL_GUARD_COMMAND, root, payload)
    assert first.returncode == 0, first.stderr
    cached = sorted(cache.rglob("aiworkhub_tool_guard*.pyc"))
    assert len(cached) == 1, [path.as_posix() for path in cache.rglob("*")]

    # Keep the header (it still matches the source) and swap the code: only a
    # run that LOADS this file can print the marker.
    header = cached[0].read_bytes()[:16]
    marker = marshal.dumps(compile("print('CACHED-NF03361')", "<cached>", "exec"))
    cached[0].write_bytes(header + marker)
    second = _run(guards.CLAUDE_TOOL_GUARD_COMMAND, root, payload)

    assert second.returncode == 0, second.stderr
    assert second.stdout.strip() == b"CACHED-NF03361"
    assert _bytecode(root) == [] or all(
        item.startswith(".aiworkhub/runtime/pycache/") for item in _bytecode(root)
    )
    assert not list(root.rglob("__pycache__"))
    assert [path.name for path in root.joinpath(".claude", "hooks").iterdir()] == [HOOK_PARTS[2]]


def test_without_the_runtime_folder_nothing_is_written(tmp_path: Path) -> None:
    with_runtime = _project(tmp_path / "with")
    without = _project(tmp_path / "without", runtime=False)
    allowed = json.loads(_pretool_payload(without))
    allowed["tool_input"] = {"command": "git status --short"}
    before = _tree(without)

    quiet = _run(guards.CLAUDE_TOOL_GUARD_COMMAND, without, json.dumps(allowed).encode("utf-8"))

    assert (quiet.returncode, quiet.stdout) == (0, b""), quiet.stderr
    assert _tree(without) == before
    assert _bytecode(without) == []
    # The verdicts do not depend on the runtime folder.
    for root in (with_runtime, without):
        denied = _run(guards.CLAUDE_TOOL_GUARD_COMMAND, root, _pretool_payload(root))
        assert denied.returncode == 0, denied.stderr
        assert b"deny" in denied.stdout
    assert _bytecode(without) == []


def test_a_cache_folder_that_cannot_be_written_changes_nothing(tmp_path: Path) -> None:
    root = _project(tmp_path)
    expected = _run(guards.CLAUDE_TOOL_GUARD_COMMAND, root, _pretool_payload(root))
    cache = root / ".aiworkhub" / "runtime" / "pycache"
    shutil.rmtree(cache, ignore_errors=True)
    cache.write_bytes(b"a file, not a folder")

    blocked = _run(guards.CLAUDE_TOOL_GUARD_COMMAND, root, _pretool_payload(root))

    assert (blocked.returncode, blocked.stdout) == (expected.returncode, expected.stdout)
    assert b"Traceback" not in blocked.stderr, blocked.stderr
    assert cache.read_bytes() == b"a file, not a folder"


@pytest.mark.parametrize("runtime", [True, False], ids=["runtime", "no-runtime"])
@pytest.mark.parametrize(("name", "command", "flag", "payload"), COMMANDS, ids=_IDS)
def test_the_script_starts_as_main_with_its_flag_and_the_hook_folder_last(
    tmp_path: Path,
    name: str,
    command: str,
    flag: str | None,
    payload: Callable[[Path], bytes],
    runtime: bool,
) -> None:
    root = _project(tmp_path, runtime=runtime, hook=FAKE_HOOK)
    hooks = str(root / ".claude" / "hooks")

    result = _run(command, root, payload(root))

    # The wake exit code 2 reaches the caller; every other command exits 0.
    assert result.returncode == (2 if flag == "--watch-wake" else 0), result.stderr
    info: dict[str, Any] = json.loads(result.stdout.decode("utf-8"))
    assert info["name"] == "__main__"
    assert info["argv"] == ([] if flag is None else [flag])
    assert info["path"][-1] == hooks and hooks not in info["path"][:-1]
    assert str(root) not in info["path"][:1]
    if runtime:
        assert info["prefix"] == str(root / ".aiworkhub" / "runtime" / "pycache")
        assert info["dont_write"] is False
    else:
        assert info["prefix"] is None
        assert info["dont_write"] is True


@pytest.mark.parametrize("runtime", [True, False], ids=["runtime", "no-runtime"])
@pytest.mark.parametrize(("name", "command", "flag", "payload"), COMMANDS, ids=_IDS)
def test_a_missing_script_exits_zero_and_writes_nothing(
    tmp_path: Path,
    name: str,
    command: str,
    flag: str | None,
    payload: Callable[[Path], bytes],
    runtime: bool,
) -> None:
    root = _project(tmp_path, runtime=runtime, hook=None)
    before = _tree(root)

    result = _run(command, root, payload(root))

    assert (result.returncode, result.stdout) == (0, b""), result.stderr
    assert _tree(root) == before


def test_pythonpath_alone_still_names_the_package_parent(tmp_path: Path) -> None:
    """``-I`` ignores PYTHONPATH for imports; the hook reads the variable itself."""

    root = _project(tmp_path)
    program = (
        "import importlib.util, sys\n"
        "sys.modules['aiworkhub'] = None\n"
        "spec = importlib.util.spec_from_file_location('hook_copy', sys.argv[1])\n"
        "module = importlib.util.module_from_spec(spec)\n"
        "spec.loader.exec_module(module)\n"
        "print(module._aiworkhub_package_parent(sys.argv[2]))\n"
    )
    env = {key: value for key, value in os.environ.items() if key != "PYTHONPATH"}
    env["PYTHONPATH"] = str(_SRC)
    result = subprocess.run(
        [sys.executable, "-I", "-c", program, str(root.joinpath(*HOOK_PARTS)), str(root)],
        capture_output=True,
        input=b"",
        cwd=root,
        env=env,
        timeout=120,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.decode("utf-8").strip() == _SRC.resolve().as_posix()


def test_a_worktree_with_the_old_command_text_is_provisioned_with_the_new_one(
    tmp_path: Path,
) -> None:
    root = tmp_path / "worktree"
    script = root.joinpath(*HOOK_PARTS)
    script.parent.mkdir(parents=True)
    script.write_bytes(HOOK_SOURCE.read_bytes())
    settings = root / ".claude" / "settings.json"
    old_row = {
        "matcher": guards.CLAUDE_TOOL_GUARD_MATCHER,
        "hooks": [{"type": "command", "command": OLD_PRETOOL_COMMAND, "timeout": 10}],
    }
    settings.write_text(json.dumps({"hooks": {"PreToolUse": [old_row]}}), encoding="utf-8")
    # Stale text: the managed path-blind denies stay, nothing reports the guard as routing.
    assert runtime_adapters.claude_tool_guard_routes_search(root) is False

    guards.apply_workspace_guards(root, read_only=False)

    rows = json.loads(settings.read_text(encoding="utf-8"))["hooks"]["PreToolUse"]
    assert [hook["command"] for row in rows for hook in row["hooks"]] == [
        guards.CLAUDE_TOOL_GUARD_COMMAND
    ]
    assert runtime_adapters.claude_tool_guard_routes_search(root) is True
    again = guards.apply_workspace_guards(root, read_only=False)
    assert again["changed"] == []


def test_the_tracked_settings_carry_what_apply_repository_guards_writes(tmp_path: Path) -> None:
    guards.apply_repository_guards(tmp_path)
    produced = json.loads((tmp_path / ".claude" / "settings.json").read_text(encoding="utf-8"))
    tracked = json.loads((REPO_ROOT / ".claude" / "settings.json").read_text(encoding="utf-8"))

    assert tracked["hooks"] == produced["hooks"]
    for _name, command, _flag, _payload in COMMANDS:
        assert command.startswith('python -I -c "') and command.endswith('"')
        assert '"' not in command[len('python -I -c "') : -1]
        assert "sys.path.append(" in command and "run_module(" in command
        assert "run_path(" not in command


def test_the_watch_wake_command_is_the_stop_command_with_its_flag() -> None:
    assert guards.CLAUDE_TOOL_GUARD_WATCH_WAKE_COMMAND == (
        guards.CLAUDE_TOOL_GUARD_STOP_COMMAND.replace("'--stop'", "'--watch-wake'")
    )
