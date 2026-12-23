"""NF-2026-03061: an AppContainer worker can run ONE command, not only whole rows.

A Windows AppContainer worker has no shell; ``validation_run`` was its only
execution and ran whole declared rows, so one build target or one test cost a
full build.  The optional ``command`` runs one shell-free argv line through the
SAME contained ``run_validations`` lane, only there, and never counts.
"""

from __future__ import annotations

import inspect
import json
import sys
from pathlib import Path

import pytest

_TESTS = Path(__file__).resolve().parent
if str(_TESTS) not in sys.path:
    sys.path.insert(0, str(_TESTS))

# The production context builder and its autouse fixtures have one owner.
from test_contained_validation_home_nf01822 import (  # noqa: E402
    METRIC,
    _container_row,
    _isolated_memo,  # noqa: F401 -- autouse fixture
    _mute_chmod,  # noqa: F401 -- autouse fixture
    _never,
    _production_ctx,
)

from aiworkhub import build_lane  # noqa: E402
from aiworkhub import worker_ai_tools_mcp as w  # noqa: E402
from aiworkhub import worker_workspace  # noqa: E402

DECLARED = "python3 emit.py"
REFUSED = w.WORKER_COMMAND_REFUSED


def _recording(monkeypatch: pytest.MonkeyPatch) -> list[tuple[list[str], dict[str, object]]]:
    calls: list[tuple[list[str], dict[str, object]]] = []

    def _run_validations(workspace, commands, **route):
        calls.append((list(commands), dict(route)))
        return [_container_row(commands[0], f"{METRIC}\n1 passed in 0.01s\n")]

    monkeypatch.setattr(worker_workspace, "run_validations", _run_validations)
    monkeypatch.setattr(w, "_run_one_validation", _never)
    return calls


def _refuse_everything(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(worker_workspace, "run_validations", _never)
    monkeypatch.setattr(w, "_run_one_validation", _never)
    monkeypatch.setattr(w, "_run_contained_validations", _never)


def test_a_command_runs_once_in_the_contained_lane(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    ctx, _runtime_dir, _worktree = _production_ctx(monkeypatch, tmp_path, [DECLARED])
    calls = _recording(monkeypatch)
    command = "python3 emit.py -k one"

    result = w.validation_run(ctx, command=command)

    assert result["ok"] is True, result
    [(commands, route)] = calls
    assert commands == [command]
    assert route["backend"] == worker_workspace.WINDOWS_APPCONTAINER_BACKEND
    assert route["adapter_id"] == "claude_cli_validation"
    assert result["evidence"] is False
    assert result["advisory_only"] is True
    assert result["mode"] == "worker_command"
    assert result["matches_declared_row"] == []
    assert result["passed"] is True
    assert "exit_preflight" not in result and "all_passed" not in result
    [row] = result["results"]
    assert row["index"] is None
    assert row["returncode"] == 0
    assert row["command"] == command
    assert METRIC in row["diagnostic_tail"]
    log = Path(row["full_output_path"])
    assert log.name.startswith("worker_command_")
    assert log.is_file()
    assert len(row["full_output_sha256"]) == 64


@pytest.mark.parametrize(
    ("command", "code"),
    [
        ("recipe:build", "recipe_row"),
        (build_lane.LANE_PREFIX + "linux", "lane_row"),
        ("git status", "host_git"),
        ("GIT.EXE status", "host_git"),
        ('"git" status', "host_git"),
        ('"C:/Program Files/Git/bin/git.exe" status', "host_git"),
        ("/usr/bin/git status", "host_git"),
        ("curl http://example.invalid", "untrusted_head"),
        ("", "command_empty"),
        ("   ", "command_empty"),
        ("python3 emit.py | tee out.txt", "command_unresolved"),
        ("python3 emit.py > out.txt", "command_unresolved"),
        ("python3 emit.py < in.txt", "command_unresolved"),
        ("python3 emit.py; python3 emit.py", "command_unresolved"),
        ("python3 `emit.py`", "command_unresolved"),
        ("python3 emit.py\npython3 emit.py", "command_unresolved"),
    ],
)
def test_forms_the_container_does_not_run_are_refused_first(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, command: str, code: str
) -> None:
    ctx, _runtime_dir, _worktree = _production_ctx(monkeypatch, tmp_path, [DECLARED])
    _refuse_everything(monkeypatch)

    result = w.validation_run(ctx, command=command)

    assert result["ok"] is False
    assert result["reason"] == REFUSED
    assert result["refusal_code"] == code, result
    assert result["evidence"] is False


@pytest.mark.parametrize(
    "command",
    [
        "C:/Windows/System32/cmd.exe /c dir",
        "/bin/sh -c true",
        "tools/run.cmd",
        # The lexer may consume backslashes; whatever head remains is refused.
        "C:\\Git\\cmd\\git.exe status",
    ],
)
def test_an_absolute_or_unresolved_head_is_refused(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, command: str
) -> None:
    ctx, _runtime_dir, _worktree = _production_ctx(monkeypatch, tmp_path, [DECLARED])
    _refuse_everything(monkeypatch)

    result = w.validation_run(ctx, command=command)

    assert result["ok"] is False
    assert result["reason"] == REFUSED
    assert result["refusal_code"] in {
        "untrusted_head", "command_unresolved", "host_git"
    }, result


@pytest.mark.parametrize(
    ("override", "code"),
    [
        ({"contained_worker": "", "contained_worker_adapter": ""}, "not_contained"),
        ({"contained_worker": "landlock"}, "backend_has_shell"),
        ({"contained_worker": "bubblewrap"}, "backend_has_shell"),
        ({"contained_worker_adapter": ""}, "adapter_unbound"),
    ],
)
def test_every_other_context_is_refused(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    override: dict[str, str],
    code: str,
) -> None:
    import dataclasses

    ctx, _runtime_dir, _worktree = _production_ctx(monkeypatch, tmp_path, [DECLARED])
    _refuse_everything(monkeypatch)
    monkeypatch.setattr(w, "_contract_packet", _never)

    result = w.validation_run(dataclasses.replace(ctx, **override), command=DECLARED)

    assert result["ok"] is False
    assert result["reason"] == REFUSED
    assert result["refusal_code"] == code
    if code in {"not_contained", "backend_has_shell"}:
        assert "own shell" in result["detail"]


@pytest.mark.parametrize("index", [0, "0", 1, -1, "first"])
def test_command_with_an_explicit_index_is_refused(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, index: object
) -> None:
    ctx, _runtime_dir, _worktree = _production_ctx(monkeypatch, tmp_path, [DECLARED])
    _refuse_everything(monkeypatch)

    result = w.validation_run(ctx, index=index, command=DECLARED)

    assert result["ok"] is False
    assert result["refusal_code"] == "command_with_index"


def test_a_read_only_card_is_refused(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    ctx, _runtime_dir, _worktree = _production_ctx(monkeypatch, tmp_path, [DECLARED])
    _refuse_everything(monkeypatch)
    packet_path = ctx.contract_packet_path
    assert packet_path is not None
    payload = json.loads(packet_path.read_text(encoding="utf-8"))
    payload["read_only"] = True
    packet_path.write_text(json.dumps(payload), encoding="utf-8")

    result = w.validation_run(ctx, command=DECLARED)

    assert result["ok"] is False
    assert result["refusal_code"] == "read_only_card"


def test_a_passing_command_never_counts_and_index_zero_still_runs(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    ctx, _runtime_dir, _worktree = _production_ctx(monkeypatch, tmp_path, [DECLARED])
    calls = _recording(monkeypatch)
    monkeypatch.setattr(w, "_auto_attach_exit_preflight", _never)

    result = w.validation_run(ctx, command=DECLARED)

    assert result["ok"] is True and result["passed"] is True
    assert result["evidence"] is False
    assert result["matches_declared_row"] == [0]
    assert "equals a declared row" in result["evidence_note"]
    assert "exit_preflight" not in result
    assert not w._VALIDATION_MEMO
    with pytest.raises(w.WorkerToolError, match="validation_output_unknown_sha256"):
        w.validation_output_page(
            ctx, full_output_sha256=result["results"][0]["full_output_sha256"]
        )

    monkeypatch.setattr(w, "_auto_attach_exit_preflight", lambda _ctx: None)
    declared = w.validation_run(ctx, index=0)

    assert len(calls) == 2
    assert calls[1][0] == [DECLARED]
    assert declared["results"][0]["unchanged_since_last_run"] is False
    assert declared["results"][0]["index"] == 0


def test_the_route_tracks_the_lane_predicates_it_mirrors() -> None:
    """Tripwire: the allow decision mirrors these exact run_validations forms."""
    source = inspect.getsource(worker_workspace.run_validations)
    assert "recipe_runner.resolve_validation_rows" in source
    assert 'command.startswith("lane:")' in source
    assert 'Path(tokens[0]).stem.lower() == "git"' in source
    assert build_lane.LANE_PREFIX == "lane:"
    for head in ("git", "GIT.EXE", "/usr/bin/git", "C:/x/git.exe", "C:\\x\\Git.Exe", "gitk", "pygit"):
        if Path(head).stem.lower() == "git":
            assert w._routes_to_host_git(head), head
    assert not w._routes_to_host_git("gitk")
    assert not w._routes_to_host_git("python3")
