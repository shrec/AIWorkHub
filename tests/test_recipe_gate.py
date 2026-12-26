"""NF-2026-02903: the recipe gate.

Hand commands a registered recipe covers stay allowed but gain an advisory hint
and one count-only log row; the hub's own pytest / ruff / node --test validation
rows bind ``hub:validation`` receipts; ``recipe_usage`` reports manager and
internal runs separately plus the hand-command matches (NF-2026-02458).
"""

from __future__ import annotations

import io
import json
import sqlite3
import sys
from pathlib import Path
from typing import Any

import pytest

_SRC = Path(__file__).resolve().parents[1] / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from aiworkhub import core, manager_operator_recipes, tool_guard_hook, worker_workspace  # noqa: E402
from aiworkhub import manager_recipe_tools as mrt  # noqa: E402
from aiworkhub import tool_recipes as tr  # noqa: E402
from aiworkhub import tool_recipes_store as store  # noqa: E402

GATE_REL = Path(*tool_guard_hook.RECIPE_GATE_HAND_COMMANDS_PARTS)
PYTEST_RECIPE_ID = "aiworkhub.validation.pytest"
_REAL_WORKTREE_PARTS = tool_guard_hook._REQUEST_WORKTREE_PARTS


@pytest.fixture(autouse=True)
def _marker_outside_pytest_tmp(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep pytest's own temp root from reading as a request worktree.

    A worker's validation run has its basetemp below ``.aiworkhub/runtime/worktrees``,
    which would make every ``tmp_path`` root a worker. The tests that mean a
    worktree put ``_REAL_WORKTREE_PARTS`` back.
    """

    monkeypatch.setattr(
        tool_guard_hook, "_REQUEST_WORKTREE_PARTS", (".aiworkhub", "runtime", "worktrees-under-test")
    )

# (tool, command, class) -- one allowed command per HAND_COMMAND_CLASSES row.
MATCHED: list[tuple[str, str, str]] = [
    ("Bash", "python -m pytest tests/test_needle_a1.py -q", "adhoc_pytest"),
    ("Bash", "tail -n 40 .aiworkhub/runtime/process_logs/needle_c3.log", "process_log_tail"),
    (
        "Bash",
        "sqlite3 .aiworkhub/tasking/task_queue.sqlite 'select needle_d4 from tasks'",
        "task_queue_read",
    ),
    (
        "Bash",
        "cat .aiworkhub/runtime/attempt-artifacts/needle_e5/validation.json",
        "attempt_validation_read",
    ),
    (
        "Bash",
        "git -C .aiworkhub/runtime/worktrees/needle_f6/worktree diff --stat",
        "worktree_file_read",
    ),
    ("PowerShell", "Get-Process -Id 4242 # needle_g7", "process_liveness"),
    ("Bash", "jq '[.[].cost_usd] | add' needle_h8.json", "cost_rollup"),
]
UNMATCHED = ["git status --short", "ls src", "echo needle_i9"]


@pytest.fixture
def hub_root(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    (root / ".aiworkhub").mkdir(parents=True)
    return root.resolve()


@pytest.fixture
def manager(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A verified manager route rooted at an isolated repository (as test_manager_recipe_tools)."""
    route = {
        "role": "manager",
        "provider": "claude",
        "repo": str(tmp_path),
        "manager_route": {"thread_id": "sess-gate", "provider": "claude"},
    }
    monkeypatch.setattr(core, "manager_bootstrap", lambda: route)
    monkeypatch.setattr(core, "writes_allowed", lambda: True)
    monkeypatch.setattr(core, "repo_root", lambda: tmp_path)
    return tmp_path


def _run_hook(root: Path, monkeypatch: pytest.MonkeyPatch, tool: str, command: str) -> None:
    monkeypatch.setenv("CLAUDE_PROJECT_DIR", str(root))
    payload = {
        "session_id": "session-gate",
        "transcript_path": str(root.parent / "transcript.jsonl"),
        "cwd": str(root),
        "hook_event_name": "PreToolUse",
        "tool_name": tool,
        "tool_input": {"command": command},
    }
    raw = json.dumps(payload).encode("utf-8")
    monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(raw), encoding="utf-8"))
    assert tool_guard_hook.main([]) == 0


def _pytest_recipe() -> tr.Recipe:
    return next(r for r in reversed(mrt.CANONICAL_RECIPES) if r.id == PYTEST_RECIPE_ID)


def _pytest_row(**extra: Any) -> dict[str, Any]:
    return {
        "command": "python -m pytest tests/test_a.py -q",
        "declared_argv": ["python", "-m", "pytest", "tests/test_a.py", "-q"],
        "returncode": 0,
        "timed_out": False,
        "duration_seconds": 1.25,
        **extra,
    }


def _usage_row(report: dict[str, Any], recipe_id: str) -> dict[str, Any]:
    return next(row for row in report["recipes"] if row["recipe_id"] == recipe_id)


# --- 1. tool_guard_hook: allow + advisory hint + one count-only row ----------


@pytest.mark.parametrize(("tool", "command", "class_id"), MATCHED)
def test_a_matched_hand_command_is_allowed_with_a_hint_and_one_count_only_row(
    hub_root: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tool: str,
    command: str,
    class_id: str,
) -> None:
    recipe_id = dict((c, r) for c, r, _ in tool_guard_hook.HAND_COMMAND_CLASSES)[class_id]

    _run_hook(hub_root, monkeypatch, tool, command)

    lines = capsys.readouterr().out.splitlines()
    assert len(lines) == 1, lines
    output = json.loads(lines[0])["hookSpecificOutput"]
    # Allow: no permissionDecision at all (an explicit "allow" would skip the
    # user's own permission prompt), only the advisory context.
    assert output == {
        "hookEventName": "PreToolUse",
        "additionalContext": tool_guard_hook.recipe_gate_hint((class_id, recipe_id)),
    }
    assert recipe_id in output["additionalContext"]
    assert manager_operator_recipes.RECIPE_RUN_TOOL in output["additionalContext"]
    log = (hub_root / GATE_REL).read_text(encoding="utf-8")
    rows = [json.loads(line) for line in log.splitlines()]
    assert len(rows) == 1
    assert set(rows[0]) == {"ts", "class", "recipe_id"}
    assert (rows[0]["class"], rows[0]["recipe_id"]) == (class_id, recipe_id)
    needle = next(token for token in command.replace("/", " ").replace("'", " ").split() if "needle" in token)
    assert needle not in log
    assert command not in log


@pytest.mark.parametrize("command", UNMATCHED)
def test_an_unmatched_command_prints_nothing_and_appends_nothing(
    hub_root: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    command: str,
) -> None:
    _run_hook(hub_root, monkeypatch, "Bash", command)

    assert capsys.readouterr().out == ""
    assert not (hub_root / GATE_REL).exists()


def test_a_root_without_aiworkhub_state_gets_no_hint_and_no_runtime_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    root = (tmp_path / "plain").resolve()
    root.mkdir()

    _run_hook(root, monkeypatch, "Bash", "python -m pytest tests -q")

    assert capsys.readouterr().out == ""
    assert not (root / ".aiworkhub").exists()


def test_two_matched_commands_append_two_rows(
    hub_root: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _run_hook(hub_root, monkeypatch, "Bash", "pytest tests/a.py")
    _run_hook(hub_root, monkeypatch, "Bash", "git status")
    _run_hook(hub_root, monkeypatch, "Bash", "ps -p 77")
    capsys.readouterr()

    rows = [json.loads(line) for line in (hub_root / GATE_REL).read_text(encoding="utf-8").splitlines()]
    assert [row["class"] for row in rows] == ["adhoc_pytest", "process_liveness"]


def test_hand_command_match_is_pure_and_ignores_non_shell_tools(hub_root: Path) -> None:
    assert tool_guard_hook.hand_command_match("Bash", {"command": "pytest -q"}) == (
        "adhoc_pytest",
        "aiworkhub.operator.repo_test_subset",
    )
    assert tool_guard_hook.hand_command_match("Read", {"command": "pytest -q"}) is None
    assert tool_guard_hook.hand_command_match("Bash", {"command": ""}) is None
    assert tool_guard_hook.hand_command_match("Bash", "pytest") is None
    # Words that merely contain a class keyword are not a match.
    assert tool_guard_hook.hand_command_match("Bash", {"command": "cat tests/test_pytest_x.py"}) is None
    assert tool_guard_hook.decide("Bash", {"command": "pytest -q"}, hub_root) is None
    assert not (hub_root / GATE_REL).exists()


@pytest.mark.parametrize(
    "command",
    [
        "pip install pytest",
        "docker ps",
        "docker compose ps",
        'git commit -m "fix pytest config"',
        "rm -rf /tmp/pytest",
        "BIN=/usr/bin/pytest",
        "python -m pip install pytest",
    ],
)
def test_a_class_word_that_is_only_an_argument_is_no_match(command: str) -> None:
    assert tool_guard_hook.hand_command_match("Bash", {"command": command}) is None


@pytest.mark.parametrize(
    ("command", "class_id"),
    [
        ("python -m pytest x", "adhoc_pytest"),
        (".venv/bin/python -I -W ignore -m py.test x", "adhoc_pytest"),
        ("uv run pytest x", "adhoc_pytest"),
        ("poetry run python -m pytest x", "adhoc_pytest"),
        ("cd a && pytest x", "adhoc_pytest"),
        ("cd a\npytest x", "adhoc_pytest"),
        ("(pytest)", "adhoc_pytest"),
        ("CI=1 NOTE='a b' ./bin/pytest x", "adhoc_pytest"),
        (r'& "C:\venv\Scripts\pytest.exe" tests', "adhoc_pytest"),
        (r"& 'C:\Program Files\py\python.exe' -m pytest tests", "adhoc_pytest"),
        ("get-process -Id 42", "process_liveness"),
        ("ps aux", "process_liveness"),
        ("ps aux | grep x", "process_liveness"),
        ("kill -0 42", "process_liveness"),
    ],
)
def test_a_class_word_in_command_position_matches(command: str, class_id: str) -> None:
    for tool in ("Bash", "PowerShell"):
        match = tool_guard_hook.hand_command_match(tool, {"command": command})
        assert match is not None and match[0] == class_id


@pytest.mark.parametrize(
    "command",
    ["python" + " -W" * 5000, "A=1 " * 5000, "\n" * 60000, ";\"" * 20000],
    # Short ids: pytest exports the id in an environment variable, capped on Windows.
    ids=["flags", "assignments", "newlines", "quotes"],
)
def test_the_gate_patterns_do_not_backtrack_on_repetitive_input(command: str) -> None:
    assert tool_guard_hook.hand_command_match("Bash", {"command": command + "x"}) is None


@pytest.mark.parametrize(
    ("transcript", "hinted"),
    [
        (b'{"name":"mcp__AIWorkHub__aiworkhub_manager_recipe_run"}\n', True),
        (b'{"name":"mcp__aiworkhub_worker_ai_tools__aiworkhub_worker_exit_preflight"}\n', False),
        (b'{"type":"user","message":{"content":"run the tests"}}\n', False),
        (None, True),  # no readable transcript: unknown keeps the hint
    ],
    ids=["manager", "worker", "mcp_absent", "unknown"],
)
def test_only_a_manager_or_unknown_session_gets_the_hint_and_the_row(
    hub_root: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    transcript: bytes | None,
    hinted: bool,
) -> None:
    if transcript is not None:
        (hub_root.parent / "transcript.jsonl").write_bytes(transcript)

    _run_hook(hub_root, monkeypatch, "Bash", "python -m pytest tests/a.py")

    assert bool(capsys.readouterr().out) is hinted
    assert (hub_root / GATE_REL).exists() is hinted


_WORKER_QUOTING_MANAGER = (
    b'{"type":"user","message":{"content":"call mcp__AIWorkHub__aiworkhub_manager_recipe_run"}}\n'
    b'{"name":"mcp__aiworkhub_worker_ai_tools__aiworkhub_worker_exit_preflight"}\n'
)
_MANAGER_QUOTING_WORKER = (
    b'{"name":"mcp__AIWorkHub__aiworkhub_manager_bootstrap"}\n'
    b'{"type":"tool_result","content":"mcp__aiworkhub_worker_ai_tools__aiworkhub_worker_x"}\n'
)


def test_a_manager_that_later_quotes_a_worker_tool_name_still_gets_hint_and_one_row(
    hub_root: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    (hub_root.parent / "transcript.jsonl").write_bytes(_MANAGER_QUOTING_WORKER)

    _run_hook(hub_root, monkeypatch, "Bash", "python -m pytest tests/a.py")

    assert capsys.readouterr().out
    rows = (hub_root / GATE_REL).read_text(encoding="utf-8").splitlines()
    assert len(rows) == 1


def test_a_worker_in_a_request_worktree_gets_neither_hint_nor_row(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(tool_guard_hook, "_REQUEST_WORKTREE_PARTS", _REAL_WORKTREE_PARTS)
    root = tmp_path.joinpath(*_REAL_WORKTREE_PARTS, "abc", "worktree")
    (root / ".aiworkhub").mkdir(parents=True)
    (root.parent / "transcript.jsonl").write_bytes(_WORKER_QUOTING_MANAGER)

    _run_hook(root.resolve(), monkeypatch, "Bash", "python -m pytest tests/a.py")

    assert capsys.readouterr().out == ""
    assert not (root / GATE_REL).exists()


def test_the_same_transcript_outside_a_worktree_counts_as_a_manager(
    hub_root: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    (hub_root.parent / "transcript.jsonl").write_bytes(_WORKER_QUOTING_MANAGER)

    _run_hook(hub_root, monkeypatch, "Bash", "python -m pytest tests/a.py")

    assert capsys.readouterr().out
    assert (hub_root / GATE_REL).exists()


@pytest.mark.parametrize(
    ("paths", "expected"),
    [
        (("C:\\r\\.AIWorkHub\\Runtime\\Worktrees\\x\\worktree",), True),
        (("/r/.aiworkhub/runtime/worktrees/x",), True),
        ((None, 7, "", "  ", "/r/.aiworkhub/runtime/worktrees"), True),
        (("/r/.aiworkhub/runtime/compact_summaries",), False),
        (("/r/.aiworkhub/runtime/worktrees2/x", "/r/.aiworkhub/worktrees/x"), False),
        ((None, 7, "", "  "), False),
        ((), False),
    ],
)
def test_in_request_worktree_compares_path_parts(
    paths: tuple[object, ...], expected: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(tool_guard_hook, "_REQUEST_WORKTREE_PARTS", _REAL_WORKTREE_PARTS)
    assert _REAL_WORKTREE_PARTS == (".aiworkhub", "runtime", "worktrees")
    assert tool_guard_hook._in_request_worktree(*paths) is expected


class _CountingFile:
    def __init__(self, handle: Any, sink: list[int]) -> None:
        self._handle = handle
        self._sink = sink

    def __enter__(self) -> "_CountingFile":
        return self

    def __exit__(self, *exc: object) -> bool:
        self._handle.close()
        return False

    def read(self, size: int = -1) -> bytes:
        data = self._handle.read(size)
        self._sink.append(len(data))
        return data


def test_the_seat_scan_of_a_manager_transcript_stops_after_the_first_hit_chunk(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    transcript = tmp_path / "big.jsonl"
    body = (
        b"mcp__AIWorkHub__aiworkhub_manager_x\n"
        + b"." * 4096
        + b"mcp__aiworkhub_worker_ai_tools__aiworkhub_worker_x\n"
    )
    transcript.write_bytes(body)
    monkeypatch.setattr(tool_guard_hook, "_TRANSCRIPT_CHUNK_BYTES", 64)
    reads: list[int] = []
    monkeypatch.setattr(
        tool_guard_hook,
        "open",
        lambda path, mode="r": _CountingFile(open(path, mode), reads),
        raising=False,
    )

    assert tool_guard_hook._session_mcp_seat(str(transcript)) == "manager"
    assert 0 < sum(reads) <= 64 + len(b"_worker_") < len(body)


def test_a_worker_server_name_split_across_scan_chunks_is_still_a_worker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    transcript = tmp_path / "split.jsonl"
    transcript.write_bytes(b"mcp__aiworkhub_worker_ai_tools__x\n")
    for size in (10, 14, 17, 21):
        monkeypatch.setattr(tool_guard_hook, "_TRANSCRIPT_CHUNK_BYTES", size)
        assert tool_guard_hook._session_mcp_seat(str(transcript)) == "worker"
        assert tool_guard_hook.aiworkhub_mcp_loaded(str(transcript)) is True


def test_the_gate_classes_cover_exactly_the_contract_hand_command_recipes() -> None:
    gate = [recipe_id for _, recipe_id, _ in tool_guard_hook.HAND_COMMAND_CLASSES]
    contract = [recipe_id for _, recipe_id in manager_operator_recipes.HAND_COMMAND_RECIPES]

    assert sorted(gate) == sorted(contract)
    assert len(set(gate)) == len(gate)
    assert set(gate) <= set(manager_operator_recipes.OPERATOR_RECIPE_IDS)
    classes = [class_id for class_id, _, _ in tool_guard_hook.HAND_COMMAND_CLASSES]
    assert len(set(classes)) == len(classes)


def test_the_gate_log_path_has_one_owner() -> None:
    assert mrt.RECIPE_GATE_HAND_COMMANDS_PARTS is tool_guard_hook.RECIPE_GATE_HAND_COMMANDS_PARTS
    assert tool_guard_hook.RECIPE_GATE_HAND_COMMANDS_PARTS == (
        ".aiworkhub", "runtime", "recipe_gate", "hand_commands.jsonl",
    )


# --- 4. the bootstrap select line --------------------------------------------


def test_the_toolsearch_select_names_carry_the_recipe_tools() -> None:
    names = tool_guard_hook.MANAGER_TOOLSEARCH_SELECT_NAMES

    assert "aiworkhub_manager_recipe_run" in names
    assert "aiworkhub_manager_recipe_list" in names
    assert manager_operator_recipes.RECIPE_RUN_TOOL in names
    assert core.MANAGER_TOOLSEARCH_SELECT_NAMES is names
    assert len(tool_guard_hook.reminder_text().encode("utf-8")) <= tool_guard_hook.REMINDER_MAX_BYTES


# --- 3. hub validation receipts ----------------------------------------------


@pytest.mark.parametrize(
    ("argv", "expected"),
    [
        (["python", "-m", "pytest", "-q", "tests/a.py"], (PYTEST_RECIPE_ID, "test_paths", ("tests/a.py",))),
        (
            ["/repo/.venv/bin/python3", "-I", "-m", "pytest", "-k", "slow", "tests/b.py"],
            (PYTEST_RECIPE_ID, "test_paths", ("tests/b.py",)),
        ),
        (["C:\\py\\python.exe", "-m", "pytest", "tests"], (PYTEST_RECIPE_ID, "test_paths", ("tests",))),
        (
            ["python", "-m", "ruff", "check", "src", "tests"],
            ("aiworkhub.validation.ruff_check", "check_paths", ("src", "tests")),
        ),
        (
            ["node", "--test", "web/a.test.js"],
            ("aiworkhub.validation.node_test", "test_paths", ("web/a.test.js",)),
        ),
        # An interpreter flag's separate value does not end the flags.
        (["python", "-W", "ignore", "-m", "pytest", "t.py"], (PYTEST_RECIPE_ID, "test_paths", ("t.py",))),
        (["python", "-X", "utf8", "-m", "pytest", "t.py"], (PYTEST_RECIPE_ID, "test_paths", ("t.py",))),
        (["python", "-W"], None),
        # A separate option value is not a path operand.
        (
            ["pytest", "--tb", "short", "--cov", "src", "-r", "fE", "--junitxml", "o.xml", "t.py"],
            (PYTEST_RECIPE_ID, "test_paths", ("t.py",)),
        ),
        (
            ["ruff", "check", "--output-format", "json", "--exclude", "build", "src"],
            ("aiworkhub.validation.ruff_check", "check_paths", ("src",)),
        ),
        # ruff's -n is the valueless --no-cache, so the next token is a path.
        (["ruff", "check", "-n", "src"], ("aiworkhub.validation.ruff_check", "check_paths", ("src",))),
        (
            ["node", "--test", "--test-concurrency", "2", "--import", "./s.mjs", "a.test.js"],
            ("aiworkhub.validation.node_test", "test_paths", ("a.test.js",)),
        ),
        (["python", "-m", "mypy", "src"], None),
        (["python", "-m", "ruff", "format", "src"], None),
        (["node", "web/a.js"], None),
        (["cmake", "--build", "out"], None),
        ([], None),
    ],
)
def test_hub_validation_recipe_names_the_hub_internal_recipe(argv: list[str], expected: Any) -> None:
    assert mrt.hub_validation_recipe(argv) == expected


def test_a_pytest_validation_row_writes_one_hub_validation_receipt(manager: Path) -> None:
    store.put_recipe(manager, _pytest_recipe())
    rows = [
        _pytest_row(),
        {"declared_argv": ["python", "-m", "mypy", "src"], "returncode": 0},
        {"declared_argv": [], "returncode": None, "skipped_after_timeout": True},
    ]

    mrt.annotate_hub_validation_receipts(manager, rows)

    receipt = rows[0]["recipe_receipt"]
    assert receipt["status"] == "stored", receipt
    assert receipt["recipe_id"] == PYTEST_RECIPE_ID
    assert receipt["actor"] == store.HUB_VALIDATION_ACTOR.key == "worker:hub:validation"
    assert receipt["stored"] is True
    assert "recipe_receipt" not in rows[1]
    assert "recipe_receipt" not in rows[2]
    assert rows[0]["returncode"] == 0
    assert store.receipt_count(manager) == 1


def test_recipe_usage_reports_internal_runs_and_leaves_manager_runs_unchanged(manager: Path) -> None:
    recipe = _pytest_recipe()
    store.put_recipe(manager, recipe)
    before = _usage_row(mrt.usage(), PYTEST_RECIPE_ID)
    assert (before["manager_runs"], before["internal_runs"]) == (0, 0)

    mrt.annotate_hub_validation_receipts(manager, [_pytest_row()])
    report = mrt.usage()

    row = _usage_row(report, PYTEST_RECIPE_ID)
    assert row["consumer"] == mrt.RECIPE_CONSUMER_HUB_INTERNAL
    assert (row["runs"], row["internal_runs"], row["manager_runs"]) == (1, 1, 0)
    assert row["exit_distribution"] == {"completed:0": 1}
    assert report["internal_run_count"] == 1
    assert report["manager_run_count"] == 0

    validated = tr.validate_invocation(
        recipe, {"test_paths": ["tests/test_a.py"]}, capabilities=recipe.capabilities
    )
    manager_receipt = tr.build_receipt(
        validated,
        repository=str(manager),
        timing=tr.TimingPlaceholder(finished_at="2026-12-20T00:00:00+00:00"),
        exit_state=tr.ExitPlaceholder(status=tr.EXIT_STATUS_COMPLETED, exit_code=1),
        actor=tr.ActorIdentity(kind=tr.ACTOR_KIND_MANAGER, provider="claude", session_id="sess-gate"),
    )
    store.put_receipt(manager, manager_receipt)

    row = _usage_row(mrt.usage(), PYTEST_RECIPE_ID)
    assert (row["runs"], row["internal_runs"], row["manager_runs"]) == (2, 1, 1)


def test_a_timed_out_or_failed_row_is_receipted_with_its_own_exit(manager: Path) -> None:
    store.put_recipe(manager, _pytest_recipe())
    rows = [
        _pytest_row(returncode=None, timed_out=True),
        _pytest_row(returncode=1, duration_seconds=2.5),
        _pytest_row(returncode=None, launch_error="FileNotFoundError", duration_seconds=0.0),
    ]

    mrt.annotate_hub_validation_receipts(manager, rows)

    assert [row["recipe_receipt"]["status"] for row in rows] == ["stored"] * 3
    row = _usage_row(mrt.usage(), PYTEST_RECIPE_ID)
    assert row["internal_runs"] == 3
    assert row["exit_distribution"] == {"completed:1": 1, "spawn_failed": 1, "timeout": 1}


def test_a_receipt_write_failure_is_recorded_on_the_row_and_never_changes_it(
    manager: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store.put_recipe(manager, _pytest_recipe())

    def _locked(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(store, "put_receipt", _locked)
    row = _pytest_row(returncode=1)
    before = dict(row)

    mrt.annotate_hub_validation_receipts(manager, [row])

    receipt = row.pop("recipe_receipt")
    assert receipt["status"] == "error"
    assert "OperationalError" in receipt["error"] and "locked" in receipt["error"]
    assert row == before


def test_a_repository_without_a_recipe_store_is_skipped_by_name_and_not_created(tmp_path: Path) -> None:
    row = _pytest_row()

    mrt.annotate_hub_validation_receipts(tmp_path, [row])

    assert row["recipe_receipt"]["status"] == "skipped"
    assert row["recipe_receipt"]["reason"] == "recipe_store_absent"
    assert not tmp_path.joinpath(*store.TOOL_RECIPES_DB_REL).exists()


def test_a_row_without_a_path_operand_is_receipted(manager: Path) -> None:
    store.put_recipe(manager, _pytest_recipe())
    row = _pytest_row(declared_argv=["python", "-m", "pytest", "-q"])

    mrt.annotate_hub_validation_receipts(manager, [row])

    # The recipe's path list may be empty: the rendered argv is this very row.
    assert row["recipe_receipt"]["status"] == "stored", row["recipe_receipt"]
    assert store.receipt_count(manager) == 1


def test_a_row_with_a_node_id_is_receipted_with_the_path_before_it(
    manager: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store.put_recipe(manager, _pytest_recipe())
    recorded: list[Any] = []
    real_validate = tr.validate_invocation

    def _spy(recipe: Any, params: Any, **kwargs: Any) -> Any:
        recorded.append(params)
        return real_validate(recipe, params, **kwargs)

    monkeypatch.setattr(tr, "validate_invocation", _spy)
    row = _pytest_row(
        declared_argv=["python", "-m", "pytest", "tests/a.py::test_x", "tests/a.py::test_y[a b]"]
    )

    mrt.annotate_hub_validation_receipts(manager, [row])

    assert row["recipe_receipt"]["status"] == "stored", row["recipe_receipt"]
    assert recorded == [{"test_paths": ["tests/a.py"]}]


@pytest.mark.parametrize(
    ("operands", "reason"),
    [([], "no_path_operand"), (["tests/a.py"], "operand_not_a_path")],
)
def test_a_row_the_recipe_refuses_is_skipped_by_name_not_an_error(
    manager: Path, monkeypatch: pytest.MonkeyPatch, operands: list[str], reason: str
) -> None:
    store.put_recipe(manager, _pytest_recipe())

    def _refuse(*_args: Any, **_kwargs: Any) -> Any:
        raise tr.RecipeError(tr.REASON_INVALID_LIST_ITEM, "refused")

    monkeypatch.setattr(tr, "validate_invocation", _refuse)
    row = _pytest_row(declared_argv=["python", "-m", "pytest", "-q", *operands])

    mrt.annotate_hub_validation_receipts(manager, [row])

    receipt = row["recipe_receipt"]
    assert (receipt["status"], receipt["reason"]) == ("skipped", reason)
    assert store.receipt_count(manager) == 0


@pytest.fixture
def validation_workspace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> worker_workspace.WorkerWorkspace:
    """A git-free workspace as test_validation_pytest_runtime_b755_v1 builds it; nothing is executed."""
    repo = tmp_path / "fake_repo"
    repo.mkdir()
    store.put_recipe(repo, _pytest_recipe())
    base = tmp_path / "worktrees" / "gate"
    path = base / "worktree"
    home = base / "home"
    path.mkdir(parents=True)
    (path / ".git").write_text(f"gitdir: {base / 'gitdir'}\n", encoding="utf-8")
    (home / "tmp").mkdir(parents=True)
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    site = tmp_path / "site-packages"
    (site / "pytest").mkdir(parents=True)
    (site / "pytest" / "__init__.py").write_text("__version__ = '0.0.0-fake'\n", encoding="utf-8")

    def _no_executable(*_args: Any, **_kwargs: Any) -> Any:
        raise worker_workspace.WorkspaceError("validation_executable_unavailable:pytest")

    completed = worker_workspace.subprocess.CompletedProcess([], 0, "", "")
    for name, value in {
        "provision_validation_exec_scratch": lambda _workspace, **_kwargs: scratch,
        "cleanup_validation_exec_scratch": lambda _path: None,
        "resolve_trusted_pytest_runtime_root": lambda *_args, **_kwargs: site.resolve(),
        "_resolve_trusted_validation_executable": _no_executable,
        "_select_module_validator_interpreter": lambda *_args, **_kwargs: (
            None, "validation_executable_no_trusted_interpreter:pytest",
        ),
        "_probe_absent_validator_modules": lambda *_args, **_kwargs: (),
        "sanitized_env": lambda *_args, **_kwargs: {},
    }.items():
        monkeypatch.setattr(worker_workspace, name, value)
    monkeypatch.setattr(worker_workspace.site, "getusersitepackages", lambda: str(site))
    monkeypatch.setattr(worker_workspace.subprocess, "run", lambda *_args, **_kwargs: completed)
    return worker_workspace.WorkerWorkspace(
        request_id="gate",
        repo=repo,
        path=path,
        home=home,
        allowed_writes=(),
        parent_baseline={},
        workspace_baseline={},
    )


def _run_pytest_row(
    workspace: worker_workspace.WorkerWorkspace, monkeypatch: pytest.MonkeyPatch, returncode: int
) -> tuple[str, list[dict[str, Any]]]:
    """``(verdict, rows)`` of one ``run_validations`` batch whose command exits ``returncode``."""
    stdout = "1 passed in 0.01s\n" if returncode == 0 else "1 failed in 0.01s\n"
    monkeypatch.setattr(
        worker_workspace,
        "_run_validation_command",
        lambda argv, **_kwargs: worker_workspace.subprocess.CompletedProcess(
            list(argv), returncode, stdout, ""
        ),
    )
    try:
        rows = worker_workspace.run_validations(
            workspace,
            ["python -m pytest -q tests/test_a.py"],
            backend=worker_workspace.VSCODE_LM_IN_PROCESS_BACKEND,
            adapter_id="glm_vscode_lm",
        )
    except worker_workspace.ValidationRunError as exc:
        return str(exc), exc.results
    return "passed", rows


@pytest.mark.parametrize("returncode", [0, 1])
def test_run_validations_stores_one_receipt_and_a_failed_write_changes_no_verdict(
    validation_workspace: worker_workspace.WorkerWorkspace,
    monkeypatch: pytest.MonkeyPatch,
    returncode: int,
) -> None:
    repo = validation_workspace.repo
    verdict, rows = _run_pytest_row(validation_workspace, monkeypatch, returncode)

    assert (verdict == "passed") is (returncode == 0)
    assert len(rows) == 1
    receipt = rows[0]["recipe_receipt"]
    assert receipt["status"] == "stored", receipt
    assert (receipt["recipe_id"], receipt["actor"]) == (PYTEST_RECIPE_ID, "worker:hub:validation")
    assert store.receipt_count(repo) == 1

    def _locked(*_args: Any, **_kwargs: Any) -> Any:
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(store, "put_receipt", _locked)
    locked_verdict, locked_rows = _run_pytest_row(validation_workspace, monkeypatch, returncode)

    assert locked_rows[0]["recipe_receipt"]["status"] == "error"
    assert store.receipt_count(repo) == 1
    assert locked_verdict == verdict
    first, second = rows[0], locked_rows[0]
    changed = {key for key in first.keys() | second.keys() if first.get(key) != second.get(key)}
    # Besides the receipt only the per-run timings may differ.
    timings = {"duration_seconds", "host_slot_wait", "host_slot_wait_seconds"}
    assert changed <= {"recipe_receipt"} | timings, sorted(changed)


# --- 2. recipe_usage hand_command_matches ------------------------------------


def test_recipe_usage_reports_hand_command_matches(
    manager: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    store.put_recipe(manager, _pytest_recipe())
    (manager / ".aiworkhub").mkdir(exist_ok=True)
    _run_hook(manager.resolve(), monkeypatch, "Bash", "python -m pytest tests/a.py")
    _run_hook(manager.resolve(), monkeypatch, "Bash", "pytest tests/b.py -q")
    _run_hook(manager.resolve(), monkeypatch, "Bash", "tail -f .aiworkhub/runtime/process_logs/r.log")
    capsys.readouterr()

    report = mrt.usage()

    matches = report["hand_command_matches"]
    assert matches["status"] == "measured"
    assert matches["total"] == 3
    assert matches["by_recipe"] == {
        "aiworkhub.operator.repo_test_subset": 2,
        "aiworkhub.operator.request_log_tail": 1,
    }
    assert _usage_row(report, PYTEST_RECIPE_ID)["hand_command_matches"] == 0


def test_hand_command_matches_absent_malformed_and_unreadable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    absent = mrt.hand_command_matches(tmp_path)
    assert (absent["status"], absent["total"], absent["by_recipe"]) == ("absent", 0, {})

    path = tmp_path.joinpath(*tool_guard_hook.RECIPE_GATE_HAND_COMMANDS_PARTS)
    path.parent.mkdir(parents=True)
    path.write_text(
        '{"ts": "2026-12-19T00:00:00Z", "class": "cost_rollup", "recipe_id": "aiworkhub.operator.usage_rollup"}\n'
        "not json\n"
        '{"ts": "2026-12-21T00:00:00Z", "class": "cost_rollup", "recipe_id": "aiworkhub.operator.usage_rollup"}\n',
        encoding="utf-8",
    )
    measured = mrt.hand_command_matches(tmp_path)
    assert measured["by_recipe"] == {"aiworkhub.operator.usage_rollup": 2}
    assert measured["malformed_lines"] == 1
    windowed = mrt.hand_command_matches(tmp_path, since="2026-12-20T00:00:00Z")
    assert windowed["by_recipe"] == {"aiworkhub.operator.usage_rollup": 1}

    def _denied(self: Path, *_args: Any, **_kwargs: Any) -> Any:
        raise PermissionError("denied")

    monkeypatch.setattr(Path, "open", _denied)
    unreadable = mrt.hand_command_matches(tmp_path)
    assert unreadable["status"] == "unreadable"
    assert unreadable["total"] is None and unreadable["by_recipe"] is None
    assert "PermissionError" in unreadable["error"]


def test_hand_command_matches_counts_the_rotated_file_too(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    live = tmp_path.joinpath(*tool_guard_hook.RECIPE_GATE_HAND_COMMANDS_PARTS)
    older = live.with_name(live.name + ".1")
    live.parent.mkdir(parents=True)
    row = '{"ts": "2026-12-19T00:00:00Z", "class": "cost_rollup", "recipe_id": "aiworkhub.operator.usage_rollup"}\n'
    live.write_text(row, encoding="utf-8")
    assert mrt.hand_command_matches(tmp_path)["rotated"] is False

    older.write_text(row * 3 + "not json\n", encoding="utf-8")
    both = mrt.hand_command_matches(tmp_path)
    assert (both["status"], both["rotated"], both["total"]) == ("measured", True, 4)
    assert both["malformed_lines"] == 1

    real_open = Path.open

    def _older_denied(self: Path, *args: Any, **kwargs: Any) -> Any:
        if self.name == older.name:
            raise PermissionError("denied")
        return real_open(self, *args, **kwargs)

    with monkeypatch.context() as patched:
        patched.setattr(Path, "open", _older_denied)
        unreadable = mrt.hand_command_matches(tmp_path)
    assert (unreadable["status"], unreadable["rotated"], unreadable["total"]) == ("unreadable", True, None)

    live.unlink()
    assert mrt.hand_command_matches(tmp_path)["total"] == 3
