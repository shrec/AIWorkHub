"""Audit of ``src/aiworkhub/tool_guard_hook.py`` (AUDIT_TOOL_GUARD_20261229).

Every ``xfail(strict=True)`` below is one proven defect: it asserts the CORRECT
behaviour through ``main([])`` (or the production function the hook calls) and
fails today.  The plain test beside it uses the same setup with a neighbouring
input that already works.  When a defect is repaired its xfail turns into an
XPASS (strict: a failure) and the marker is dropped.  The last section holds
passing tests that count what one hook run costs and what is repeated.
"""

from __future__ import annotations

import io
import json
import sqlite3
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

_SRC = Path(__file__).resolve().parents[1] / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from aiworkhub import tool_guard_hook as hook  # noqa: E402

FILE = "src/aiworkhub/tool_guard_hook.py"
MCP_TRANSCRIPT_LINE = (
    b'{"type":"assistant","message":{"content":[{"type":"tool_use",'
    b'"name":"mcp__AIWorkHub__aiworkhub_manager_source_graph_query"}]}}\n'
)
HAND_COMMAND = "sqlite3 .aiworkhub/tasking/task_queue.sqlite 'select needle from tasks'"

Raw = Callable[[str, dict[str, Any]], str]


@pytest.fixture(autouse=True)
def _pytest_temp_is_no_request_worktree(monkeypatch: pytest.MonkeyPatch) -> None:
    """A worker's pytest basetemp sits below the worktrees dir and would read as a worker."""

    monkeypatch.setattr(
        hook, "_REQUEST_WORKTREE_PARTS", (".aiworkhub", "runtime", "worktrees-under-test")
    )


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    """AIWorkHub state, an indexed source file, an unindexed file and an MCP transcript."""

    root = tmp_path / "repo"
    files = {
        "src/x.py": "foo = 1\n",
        "notes.txt": "needle\n",
        ".aiworkhub/runtime/x.json": "{}\n",
        ".aiworkhub/tasking/task_queue.sqlite": "",
    }
    for rel, text in files.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(text.encode("utf-8"))
    # The session loaded an AIWorkHub MCP tool, so R1-R7 deny instead of relaxing to a hint.
    (tmp_path / "transcript.jsonl").write_bytes(MCP_TRANSCRIPT_LINE)
    return root.resolve()


@pytest.fixture
def raw(
    repo: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> Raw:
    """Run ``main([])`` on one PreToolUse payload and return what it printed."""

    def run(tool: str, tool_input: dict[str, Any]) -> str:
        payload = {
            "session_id": "session-audit",
            "transcript_path": str(repo.parent / "transcript.jsonl"),
            "cwd": str(repo),
            "hook_event_name": "PreToolUse",
            "tool_name": tool,
            "tool_input": tool_input,
        }
        data = json.dumps(payload).encode("utf-8")
        monkeypatch.setenv("CLAUDE_PROJECT_DIR", str(repo))
        monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(data), encoding="utf-8"))
        assert hook.main([]) == 0
        return capsys.readouterr().out

    return run


def _denial(out: str) -> str | None:
    """The deny reason, or None when the call was allowed (with or without a hint)."""

    if not out:
        return None
    lines = out.splitlines()
    assert len(lines) == 1, out
    output = json.loads(lines[0])["hookSpecificOutput"]
    if output.get("permissionDecision") != "deny":
        return None
    return str(output["permissionDecisionReason"])


# --- D1: the asyncRewake wake is never armed through the stable launcher -------------


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason=(
        f"AUDIT high {FILE}:3310-3312 watch_wake_child needs PYTHONPATH in the launcher env, "
        "but the stable launcher (installed runtime) returns env {}; the Stop --watch-wake "
        "row then arms nothing and a manager waiting on a callback is never woken "
        "(rehydrate_brief 3477-3479 has the same test: no compaction brief); "
        "trigger: Stop event, --watch-wake, installed runtime"
    ),
)
def test_watch_wake_child_arms_through_the_stable_launcher(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    stable = (["/usr/bin/python3", "/runtime/stable_entry.py", hook.WATCHER_MODULE], {})
    monkeypatch.setattr(hook, "_stable_module_launcher", lambda module: stable)
    child = hook.watch_wake_child(tmp_path, "session-1", 120)
    assert child is not None
    assert child[0][:3] == stable[0]


def test_watch_wake_child_arms_through_the_source_checkout_launcher(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(hook, "_stable_module_launcher", lambda module: None)
    monkeypatch.setattr(hook, "_aiworkhub_package_parent", lambda root: "/pkg")
    child = hook.watch_wake_child(tmp_path, "session-1", 120)
    assert child is not None
    assert child[0][1:3] == ["-m", hook.WATCHER_MODULE]
    assert "PYTHONPATH" in child[1]


# --- D2: a shell redirect overwrites an indexed file that Write may not touch --------


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason=(
        f"AUDIT medium {FILE}:670-685 _flush drops every '>' target, so R7 never sees it: "
        "an existing indexed file is overwritten whole, unverified, past the semantic-edit "
        "tools; trigger: Bash echo 'foo = 2' > src/x.py"
    ),
)
def test_redirect_over_an_indexed_file_is_refused(repo: Path, raw: Raw) -> None:
    assert _denial(raw("Bash", {"command": "echo 'foo = 2' > src/x.py"})) is not None


def test_write_over_an_indexed_file_is_refused(repo: Path, raw: Raw) -> None:
    out = raw("Write", {"file_path": str(repo / "src" / "x.py"), "content": "foo = 2\n"})
    assert _denial(out) is not None


# --- D3: kill by name through pgrep ---------------------------------------------------


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason=(
        f"AUDIT medium {FILE}:1928-1938 _pattern_kill knows pkill/killall/taskkill/"
        "Stop-Process only; pgrep output fed to kill is the same kill by name and can "
        "end a user's or another session's process; trigger: Bash kill $(pgrep -f vite)"
    ),
)
def test_kill_of_a_pgrep_result_is_refused(repo: Path, raw: Raw) -> None:
    assert _denial(raw("Bash", {"command": "kill $(pgrep -f vite)"})) is not None


def test_pkill_is_refused_and_kill_of_a_pid_is_allowed(repo: Path, raw: Raw) -> None:
    assert _denial(raw("Bash", {"command": "pkill -f vite"})) is not None
    assert _denial(raw("Bash", {"command": "kill 1234"})) is None


# --- D4: Grep with a glob and no path ---------------------------------------------------


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason=(
        f"AUDIT medium {FILE}:2057-2065 _discovery_tool_verdict judges Grep by path only and "
        "never reads glob/type, so a search limited to unindexed *.txt files is denied R1; "
        "trigger: Grep {pattern: needle, glob: *.txt} without path"
    ),
)
def test_grep_limited_to_unindexed_files_by_glob_is_allowed(repo: Path, raw: Raw) -> None:
    assert _denial(raw("Grep", {"pattern": "needle", "glob": "*.txt"})) is None


def test_grep_of_one_unindexed_file_is_allowed(repo: Path, raw: Raw) -> None:
    out = raw("Grep", {"pattern": "needle", "path": str(repo / "notes.txt")})
    assert _denial(out) is None


# --- D5: git grep with a pathspec ----------------------------------------------------------


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason=(
        f"AUDIT medium {FILE}:1584-1590 _git_verdict treats every 'git grep' as a search "
        "of '.', whatever the pathspec, so a search of one unindexed file is denied R1 while "
        "'grep needle notes.txt' passes; trigger: Bash git grep -n needle -- notes.txt"
    ),
)
def test_git_grep_of_an_unindexed_pathspec_is_allowed(repo: Path, raw: Raw) -> None:
    assert _denial(raw("Bash", {"command": "git grep -n needle -- notes.txt"})) is None


def test_grep_of_an_unindexed_file_is_allowed(repo: Path, raw: Raw) -> None:
    assert _denial(raw("Bash", {"command": "grep needle notes.txt"})) is None


# --- D6: find with a depth limit ----------------------------------------------------------


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason=(
        f"AUDIT low {FILE}:1608-1619 _listing_command denies find as a recursive listing "
        "even when -maxdepth 1 makes it one directory level, the same as 'ls'; "
        "trigger: Bash find . -maxdepth 1 -type f"
    ),
)
def test_find_limited_to_one_level_is_allowed(repo: Path, raw: Raw) -> None:
    assert _denial(raw("Bash", {"command": "find . -maxdepth 1 -type f"})) is None


def test_ls_of_one_directory_is_allowed(repo: Path, raw: Raw) -> None:
    assert _denial(raw("Bash", {"command": "ls src"})) is None


# --- (a) the cost of one hook run on a plain allowed call --------------------------------


def _spy_costs(monkeypatch: pytest.MonkeyPatch) -> dict[str, int]:
    counts = {"policy": 0, "sqlite_connect": 0, "process_spawn": 0}
    real_policy = hook.load_index_policy
    real_connect = sqlite3.connect
    real_run = subprocess.run
    real_popen = subprocess.Popen

    def policy(*args: Any, **kwargs: Any) -> Any:
        counts["policy"] += 1
        return real_policy(*args, **kwargs)

    def connect(*args: Any, **kwargs: Any) -> Any:
        counts["sqlite_connect"] += 1
        return real_connect(*args, **kwargs)

    def run(*args: Any, **kwargs: Any) -> Any:
        counts["process_spawn"] += 1
        return real_run(*args, **kwargs)

    def popen(*args: Any, **kwargs: Any) -> Any:
        counts["process_spawn"] += 1
        return real_popen(*args, **kwargs)

    monkeypatch.setattr(hook, "load_index_policy", policy)
    monkeypatch.setattr(sqlite3, "connect", connect)
    monkeypatch.setattr(subprocess, "run", run)
    monkeypatch.setattr(subprocess, "Popen", popen)
    return counts


def test_a_plain_allowed_call_loads_the_policy_once_and_opens_no_database_or_process(
    repo: Path, raw: Raw, monkeypatch: pytest.MonkeyPatch
) -> None:
    counts = _spy_costs(monkeypatch)
    assert raw("Bash", {"command": "echo hi"}) == ""
    assert counts == {"policy": 1, "sqlite_connect": 0, "process_spawn": 0}


def test_a_scratch_command_loads_the_policy_at_most_twice(
    repo: Path, raw: Raw, monkeypatch: pytest.MonkeyPatch
) -> None:
    # scratch_reader_match (2388-2431) rebuilds the policy and the membership that
    # _evaluate already built; the count is 2 where 1 would do.
    counts = _spy_costs(monkeypatch)
    assert raw("Bash", {"command": "echo hi > .scratch/s1/out.txt"}) == ""
    assert 1 <= counts["policy"] <= 2


# --- (b) advice that reaches a session more than once -------------------------------------


def test_b_a_matching_hand_command_gets_the_same_hint_on_every_call(
    repo: Path, raw: Raw
) -> None:
    first = raw("Bash", {"command": HAND_COMMAND})
    second = raw("Bash", {"command": HAND_COMMAND})
    assert first != ""
    assert "additionalContext" in first
    assert second == first


def test_b_every_deny_repeats_the_same_restart_hint(repo: Path, raw: Raw) -> None:
    reasons = [
        _denial(raw("Bash", {"command": "cat src/x.py"})),
        _denial(raw("Bash", {"command": "rg foo src"})),
    ]
    suffix = " " + hook.DENY_RESTART_HINT
    assert all(reason is not None and reason.endswith(suffix) for reason in reasons)


