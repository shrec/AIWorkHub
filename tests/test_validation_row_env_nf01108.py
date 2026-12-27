"""NF-2026-01108: a validation row may set allowlisted env with leading assignments.

Hosted project report 2026-12-02: Qt tests need ``QT_QPA_PLATFORM=offscreen``
(and sometimes a PATH entry) but a validation row could not carry env, so
cards fell back to ``git diff --check``. A row stays a plain string; POSIX-style
leading ``NAME=VALUE`` assignments are parsed by ONE shared parser
(``validation_row_env.split_leading_assignments``), refused at task creation
when denied or not allowlisted, stripped before executable resolution, applied
to that row's sanitized lane env only, and recorded in the row receipt.

The acceptance row is used verbatim: its ``;`` sits inside a quoted ``-c``
argument, which the shell-free tokenizer now keeps as an ordinary character,
while an unquoted ``;`` is still refused as shell syntax.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from aiworkhub import (
    host_validation_stage,
    process_launcher_validation,
    task_scope_contract,
    validation_row_env,
    validation_runner,
    validation_skip_audit,
    worker_workspace,
)

QT_ROW = (
    "QT_QPA_PLATFORM=offscreen python -c "
    "\"import os,sys; sys.exit(os.environ['QT_QPA_PLATFORM']!='offscreen')\""
)


def _card(*validation: str, **extra: object) -> dict[str, object]:
    return {"objective": "fix the thing", "validation": list(validation), **extra}


def _workspace(tmp_path: Path) -> worker_workspace.WorkerWorkspace:
    worktree = tmp_path / "worktree"
    home = tmp_path / "home"
    worktree.mkdir()
    home.mkdir()
    return worker_workspace.WorkerWorkspace(
        request_id="nf01108",
        repo=tmp_path,
        path=worktree,
        home=home,
        allowed_writes=(),
        parent_baseline={},
        workspace_baseline={},
    )


# ---------------------------------------------------------------------------
# The shared parser
# ---------------------------------------------------------------------------


def test_allowlisted_assignments_are_split_from_the_real_command() -> None:
    row_env, rest = validation_row_env.split_leading_assignments(
        ["QT_QPA_PLATFORM=offscreen", "LC_ALL=C.UTF-8", "PATH+=tools/bin", "python", "-V"]
    )

    assert rest == ["python", "-V"]
    assert row_env.assignments == (("QT_QPA_PLATFORM", "offscreen"), ("LC_ALL", "C.UTF-8"))
    assert row_env.path_prepend == ("tools/bin",)
    assert row_env.receipt() == {
        "schema_id": validation_row_env.SCHEMA_ID,
        "names": ["QT_QPA_PLATFORM", "LC_ALL", "PATH"],
        "values": {"QT_QPA_PLATFORM": "offscreen", "LC_ALL": "C.UTF-8"},
        "path_prepend": ["tools/bin"],
    }


@pytest.mark.parametrize(
    "name",
    [
        "LANG", "TZ", "NO_COLOR", "FORCE_COLOR", "CI", "PYTHONHASHSEED", "PYTHONUTF8",
        "QT_QPA_PLATFORM", "LC_ALL", "MESA_OFFSCREEN",
    ],
)
def test_allowlist_patterns_accept(name: str) -> None:
    assert validation_row_env.name_refusal(name) is None


@pytest.mark.parametrize(
    "name",
    [
        "GITHUB_TOKEN", "PYTHONPATH", "HOME", "USERPROFILE", "LD_PRELOAD", "DYLD_LIBRARY_PATH",
        "AIWORKHUB_ROLE", "MY_SECRET", "API_KEY", "DB_PASSWORD", "AWS_CREDENTIALS",
        "GIT_AUTHOR", "QT_AUTH_TOKEN",
    ],
)
def test_denied_names_are_refused_by_name_before_the_allowlist(name: str) -> None:
    assert validation_row_env.name_refusal(name) == "denied"
    with pytest.raises(validation_row_env.RowEnvError) as caught:
        validation_row_env.split_leading_assignments([f"{name}=x", "python", "-V"])
    assert caught.value.name == name
    assert caught.value.reason == f"validation_env_assignment_not_supported:{name}:denied"


@pytest.mark.parametrize(
    "token,why",
    [
        ("FOO=bar", "not_allowlisted"),
        ("lower=bar", "invalid_name"),
        ("PATH=/usr/bin", "path_replace_forbidden"),
        ("LANG+=C", "append_only_path"),
    ],
)
def test_other_refusals_name_the_variable(token: str, why: str) -> None:
    name = token.split("+=")[0].split("=")[0]
    with pytest.raises(validation_row_env.RowEnvError) as caught:
        validation_row_env.split_leading_assignments([token, "python", "-V"])
    assert caught.value.reason == f"validation_env_assignment_not_supported:{name}:{why}"
    assert caught.value.name == name


def test_assignments_without_a_command_are_refused() -> None:
    with pytest.raises(validation_row_env.RowEnvError, match="without_executable"):
        validation_row_env.split_leading_assignments(["QT_QPA_PLATFORM=offscreen"])


@pytest.mark.parametrize("directory", ["../outside", "a/../../b", "~/bin", "bin:/usr/bin", "$HOME/bin"])
def test_path_prepend_must_stay_under_the_workspace(directory: str) -> None:
    with pytest.raises(validation_row_env.RowEnvError) as caught:
        validation_row_env.split_leading_assignments([f"PATH+={directory}", "tool"], read_roots=())
    assert caught.value.name == "PATH"


def test_absolute_path_prepend_needs_a_read_root(tmp_path: Path) -> None:
    root = tmp_path / "sdk"
    inside = str(root / "bin")
    with pytest.raises(validation_row_env.RowEnvError, match="path_outside_roots"):
        validation_row_env.split_leading_assignments([f"PATH+={inside}", "tool"], read_roots=())
    row_env, rest = validation_row_env.split_leading_assignments(
        [f"PATH+={inside}", "tool"], read_roots=(str(root),)
    )
    assert row_env.path_prepend == (inside,) and rest == ["tool"]


def test_path_is_prepended_never_replaced(tmp_path: Path) -> None:
    (tmp_path / "tools" / "bin").mkdir(parents=True)
    row_env, _ = validation_row_env.split_leading_assignments(["PATH+=tools/bin", "tool"])
    dirs = validation_row_env.resolve_path_prepend(row_env, workspace_root=tmp_path)
    env = validation_row_env.apply_row_env({"PATH": "/usr/bin"}, row_env, dirs)

    path_key = next(key for key in env if key.upper() == "PATH")
    entries = env[path_key].split(validation_row_env.os.pathsep)
    assert entries[0] == str((tmp_path / "tools" / "bin").resolve())
    assert entries[-1] == "/usr/bin"


def test_path_prepend_through_a_symlink_escape_is_refused(tmp_path: Path) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    root = tmp_path / "ws"
    root.mkdir()
    try:
        (root / "link").symlink_to(outside, target_is_directory=True)
    except OSError:
        pytest.skip("symlink creation is not permitted on this host")
    row_env, _ = validation_row_env.split_leading_assignments(["PATH+=link", "tool"])
    with pytest.raises(validation_row_env.RowEnvError, match="path_outside_roots"):
        validation_row_env.resolve_path_prepend(row_env, workspace_root=root)


# ---------------------------------------------------------------------------
# Task creation
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("name", ["GITHUB_TOKEN", "PYTHONPATH"])
def test_denied_name_is_refused_at_task_creation_with_the_name(tmp_path: Path, name: str) -> None:
    card = _card("python -m pytest -q tests/ok.py", f"{name}=x python -m pytest -q tests/x.py")
    refusal = task_scope_contract.creation_scope_refusal(tmp_path, card)

    assert refusal is not None and refusal["ok"] is False
    assert refusal["reason"] == "validation_row_env_refused"
    assert refusal["name"] == name
    assert refusal["validation_index"] == 1
    assert name in refusal["stderr"]
    assert refusal["stderr"] == (
        f"validation_row_env_refused:validation_env_assignment_not_supported:{name}:denied"
    )
    assert task_scope_contract.creation_scope_reason(tmp_path, card) == refusal["stderr"]


def test_non_allowlisted_name_is_refused_at_task_creation(tmp_path: Path) -> None:
    refusal = task_scope_contract.creation_scope_refusal(
        tmp_path, _card("cd sub && FOO=1 python -m pytest -q x.py")
    )
    assert refusal is not None
    assert refusal["name"] == "FOO"
    assert refusal["stderr"].endswith("FOO:not_allowlisted")


def test_path_prepend_outside_workspace_and_read_roots_is_refused_at_creation(tmp_path: Path) -> None:
    sdk = tmp_path / "sdk"
    outside_row = f"PATH+={tmp_path / 'elsewhere'} tool --check"
    refusal = task_scope_contract.creation_scope_refusal(
        tmp_path, _card(outside_row, read_roots=[str(sdk)])
    )
    assert refusal is not None and refusal["name"] == "PATH"
    assert "path_outside_roots" in refusal["stderr"]

    inside_row = f"PATH+={sdk / 'bin'} tool --check"
    assert task_scope_contract.creation_scope_refusal(
        tmp_path, _card(inside_row, read_roots=[str(sdk)])
    ) is None
    assert task_scope_contract.creation_scope_refusal(
        tmp_path, _card("PATH+=tools/bin tool --check")
    ) is None


@pytest.mark.parametrize(
    "row",
    [QT_ROW, "LANG=C.UTF-8 TZ=UTC python -m pytest -q tests/x.py", "TMPDIR=/dev/shm bash t.sh"],
)
def test_allowlisted_rows_are_accepted_at_creation(tmp_path: Path, row: str) -> None:
    card = _card(row)
    assert task_scope_contract.creation_scope_refusal(tmp_path, card) is None
    assert task_scope_contract.creation_scope_reason(tmp_path, card) is None


def test_placeholder_head_is_found_behind_assignments(tmp_path: Path) -> None:
    refusal = task_scope_contract.creation_scope_refusal(
        tmp_path, _card("QT_QPA_PLATFORM=offscreen {python} -m pytest -q tests/x.py")
    )
    assert refusal is not None
    assert refusal["reason"] == "validation_head_placeholder_unresolved"
    assert refusal["head"] == "{python}"


# ---------------------------------------------------------------------------
# Lane parse: assignments never reach executable resolution as argv[0]
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "row,cd",
    [
        ("QT_QPA_PLATFORM=offscreen PATH+=bin python3 -m pytest -q x.py", None),
        ("cd sub && QT_QPA_PLATFORM=offscreen python3 -m pytest -q x.py", "sub"),
        ("QT_QPA_PLATFORM=offscreen cd sub && python3 -m pytest -q x.py", "sub"),
    ],
)
def test_lane_parse_strips_assignments_before_argv0(row: str, cd: str | None) -> None:
    argv, components, tmpdir, cd_relative, row_env = (
        worker_workspace._parse_validation_command_with_env(row)
    )
    assert argv[0] == "python3"
    assert worker_workspace.validation_argv(row) == argv
    assert worker_workspace._parse_validation_command_detailed(row) == (argv, (), None, cd)
    assert (components, tmpdir, cd_relative) == ((), None, cd)
    assert "QT_QPA_PLATFORM" in row_env.names


def test_lane_parse_refuses_denied_name_and_split_prefix() -> None:
    with pytest.raises(worker_workspace.WorkspaceError, match="GITHUB_TOKEN:denied"):
        worker_workspace.parse_validation_command("GITHUB_TOKEN=x python3 x.py")
    with pytest.raises(worker_workspace.WorkspaceError, match="split_forbidden"):
        worker_workspace.parse_validation_command("LANG=C cd sub && TZ=UTC python3 x.py")


def test_legacy_pythonpath_channel_is_unchanged_in_the_lane() -> None:
    assert worker_workspace._parse_validation_command_detailed(
        "PYTHONPATH=. python3 -m pytest -q x.py"
    ) == (["python3", "-m", "pytest", "-q", "x.py"], (".",), None, None)
    with pytest.raises(worker_workspace.WorkspaceError, match="multiple"):
        worker_workspace.parse_validation_command("PYTHONPATH=. LANG=C python3 x.py")


def test_segment_classifier_strips_path_append_tokens() -> None:
    segments = validation_runner._command_segments("PATH+=bin QT_QPA_PLATFORM=offscreen pytest -q")
    assert segments == [["pytest", "-q"]]


# ---------------------------------------------------------------------------
# Host validation stage applies the same parse
# ---------------------------------------------------------------------------


def test_host_commands_accept_allowlisted_and_refuse_denied_assignments() -> None:
    accepted = host_validation_stage._commands([["QT_QPA_PLATFORM=offscreen", "pytest", "-q"]])
    assert accepted == (("QT_QPA_PLATFORM=offscreen", "pytest", "-q"),)
    with pytest.raises(host_validation_stage.HostStageError, match="GITHUB_TOKEN:denied"):
        host_validation_stage._commands([["GITHUB_TOKEN=x", "pytest", "-q"]])


def test_env_skip_route_carries_the_row_env_to_the_host_stage() -> None:
    row = "QT_QPA_PLATFORM=offscreen python -m pytest -q tests/test_gui.py"
    key = next(iter(validation_skip_audit.ENV_SKIP_ROUTED_KEYS))
    routes = host_validation_stage._env_skip_routes(
        [{validation_skip_audit.HOST_STAGE_COMMAND: row, key: ["tests/test_gui.py"]}], [row]
    )
    assert routes == [
        (["QT_QPA_PLATFORM=offscreen", "python", "-m", "pytest", "-q", "tests/test_gui.py"],
         ["tests/test_gui.py"])
    ]


def test_host_validation_command_applies_env_and_resolves_the_real_command(tmp_path: Path) -> None:
    workspace = _workspace(tmp_path)
    (workspace.path / "tools" / "bin").mkdir(parents=True)
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    tokens, env = host_validation_stage.validation_command(
        workspace,
        ["QT_QPA_PLATFORM=offscreen", "PATH+=tools/bin", "python", "-c", "pass"],
        scratch,
    )
    assert not validation_row_env.ASSIGNMENT_TOKEN_RE.match(tokens[0])
    assert env["QT_QPA_PLATFORM"] == "offscreen"
    path_key = next(key for key in env if key.upper() == "PATH")
    first = env[path_key].split(validation_row_env.os.pathsep)[0]
    assert first == str((workspace.path / "tools" / "bin").resolve())


# ---------------------------------------------------------------------------
# One shared parser; existing keys already cover the env
# ---------------------------------------------------------------------------


def test_every_call_site_uses_the_one_shared_parser(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    real = validation_row_env.split_leading_assignments
    calls: list[tuple[str, ...]] = []

    def spy(argv, **kwargs):
        calls.append(tuple(argv))
        return real(argv, **kwargs)

    monkeypatch.setattr(validation_row_env, "split_leading_assignments", spy)

    task_scope_contract.creation_scope_reason(tmp_path, _card("LANG=C python -V"))
    assert ("LANG=C", "python", "-V") in calls
    calls.clear()
    worker_workspace.parse_validation_command("TZ=UTC python -V")
    assert ("TZ=UTC", "python", "-V") in calls
    calls.clear()
    host_validation_stage._commands([["CI=1", "pytest", "-q"]])
    assert ("CI=1", "pytest", "-q") in calls


def test_existing_digest_keys_cover_the_row_env() -> None:
    inputs = {"candidate": {"a.py": "0" * 64}}
    plain = "python -m pytest -q tests/test_gui.py"
    offscreen = f"QT_QPA_PLATFORM=offscreen {plain}"
    minimal = f"QT_QPA_PLATFORM=minimal {plain}"
    digests = {
        process_launcher_validation._accept_row_digest(row, inputs)
        for row in (plain, offscreen, minimal)
    }
    assert len(digests) == 3


# ---------------------------------------------------------------------------
# The acceptance row passes in the lane and its receipt names the variable
# ---------------------------------------------------------------------------


def test_acceptance_row_passes_in_the_lane_and_receipt_names_the_variable(tmp_path: Path) -> None:
    workspace = _workspace(tmp_path)
    results = worker_workspace.run_validations(
        workspace,
        [QT_ROW],
        backend=worker_workspace.VSCODE_LM_IN_PROCESS_BACKEND,
        adapter_id="vscode_lm",
    )

    assert len(results) == 1
    row = results[0]
    assert row["returncode"] == 0, row.get("stderr_tail")
    assert row["command"] == QT_ROW
    assert row["declared_argv"][0] == "python"
    assert not validation_row_env.ASSIGNMENT_TOKEN_RE.match(row["executed_argv"][0])
    assert row["row_env"]["names"] == ["QT_QPA_PLATFORM"]
    assert row["row_env"]["values"] == {"QT_QPA_PLATFORM": "offscreen"}


def test_env_is_applied_to_its_own_row_only(tmp_path: Path) -> None:
    workspace = _workspace(tmp_path)
    probe = "python -c \"import os,sys; sys.exit('QT_QPA_PLATFORM' in os.environ)\""
    results = worker_workspace.run_validations(
        workspace,
        [QT_ROW, probe],
        backend=worker_workspace.VSCODE_LM_IN_PROCESS_BACKEND,
        adapter_id="vscode_lm",
    )
    assert [row["returncode"] for row in results] == [0, 0]
    assert "row_env" not in results[1]


def test_path_append_is_prepended_in_the_lane(tmp_path: Path) -> None:
    workspace = _workspace(tmp_path)
    (workspace.path / "tools" / "bin").mkdir(parents=True)
    row = (
        "PATH+=tools/bin python -c \"import os,sys; first = os.environ['PATH']"
        ".split(os.pathsep)[0].replace(chr(92), '/'); sys.exit(not first.endswith('tools/bin'))\""
    )
    results = worker_workspace.run_validations(
        workspace,
        [row],
        backend=worker_workspace.VSCODE_LM_IN_PROCESS_BACKEND,
        adapter_id="vscode_lm",
    )
    assert results[0]["returncode"] == 0, results[0].get("stderr_tail")
    assert results[0]["row_env"]["names"] == ["PATH"]
    assert results[0]["row_env"]["path_prepend"] == ["tools/bin"]
    assert results[0]["row_env"]["values"] == {}


@pytest.mark.parametrize(
    "row",
    ["python x.py; echo hi", "python x.py;echo hi", "QT_QPA_PLATFORM=offscreen python x.py ; rm -rf /"],
)
def test_unquoted_semicolon_is_still_shell_syntax(row: str) -> None:
    with pytest.raises(worker_workspace.WorkspaceError, match="validation_shell_syntax_forbidden"):
        worker_workspace.parse_validation_command(row)


def test_quoted_semicolon_stays_inside_its_argument() -> None:
    argv = worker_workspace.validation_argv(QT_ROW)
    assert argv[:2] == ["python", "-c"]
    assert argv[2].startswith("import os,sys; sys.exit(")
    assert len(argv) == 3


@pytest.mark.parametrize(
    ("row", "argument"),
    [
        ('ctest -R "^(a|b)$"', "^(a|b)$"),
        ("python -c 'print(1 > 0)'", "print(1 > 0)"),
        ('pytest -k "a<b;c"', "a<b;c"),
    ],
)
def test_quoted_pipe_and_redirect_stay_inside_their_argument(row: str, argument: str) -> None:
    assert worker_workspace.validation_argv(row)[-1] == argument


@pytest.mark.parametrize("row", ["pytest|tee x", "pytest >out", "pytest 2>&1", "sort <x", "a || b"])
def test_unquoted_pipe_and_redirect_are_still_shell_syntax(row: str) -> None:
    with pytest.raises(worker_workspace.WorkspaceError, match="validation_shell_syntax_forbidden"):
        worker_workspace.parse_validation_command(row)


# ---------------------------------------------------------------------------
# Review rework (r1): one test per confirmed defect
# ---------------------------------------------------------------------------


def _path_entries(env: dict[str, str]) -> list[str]:
    path_key = next(key for key in env if key.upper() == "PATH")
    return env[path_key].split(validation_row_env.os.pathsep)


def test_in_sandbox_resolver_carries_the_lanes_own_env_overlay(tmp_path: Path) -> None:
    """Defect 1: the advisory resolver no longer drops the stripped assignments."""

    workspace = _workspace(tmp_path)
    (workspace.path / "tools" / "bin").mkdir(parents=True)
    sdk = tmp_path / "sdk"
    (sdk / "bin").mkdir(parents=True)
    card = {"read_roots": [str(sdk)]}
    row = f"QT_QPA_PLATFORM=offscreen PATH+=tools/bin PATH+={sdk / 'bin'} python -c pass"

    resolution = worker_workspace.resolve_worker_validation_argv(workspace, row, card=card)

    assert not validation_row_env.ASSIGNMENT_TOKEN_RE.match(resolution["argv"][0])
    overlay = resolution["row_env_overlay"]
    assert overlay["assignments"] == {"QT_QPA_PLATFORM": "offscreen"}
    # The advisory child env is byte-identical to the coordinator lane's overlay.
    row_read_roots = validation_row_env.lane_read_roots(workspace, card)
    row_env = worker_workspace._parse_validation_command_with_env(
        row, read_roots=row_read_roots
    )[4]
    lane = validation_row_env.apply_for_workspace(
        {"PATH": "/usr/bin"},
        row_env,
        worker_workspace.WorkspaceError,
        workspace_root=workspace.path,
        read_roots=row_read_roots,
    )
    advisory = validation_row_env.apply_resolved_overlay({"PATH": "/usr/bin"}, overlay)
    assert advisory == lane
    assert advisory["QT_QPA_PLATFORM"] == "offscreen"
    assert _path_entries(advisory) == [
        str((workspace.path / "tools" / "bin").resolve()),
        str((sdk / "bin").resolve()),
        "/usr/bin",
    ]
    # A row without assignments carries no overlay and leaves the env untouched.
    plain = worker_workspace.resolve_worker_validation_argv(workspace, "python -c pass")
    assert plain["row_env_overlay"] is None
    assert validation_row_env.apply_resolved_overlay({"PATH": "/usr/bin"}, None) == {
        "PATH": "/usr/bin"
    }
    # Without the card's read_root the absolute PATH+= is refused, as in the lane.
    with pytest.raises(worker_workspace.WorkspaceError, match="path_outside_roots"):
        worker_workspace.resolve_worker_validation_argv(workspace, row)


def test_host_stage_accepts_path_prepend_under_a_card_read_root(tmp_path: Path) -> None:
    """Defect 2: the host stage uses the card's read_roots, exactly as the lane does."""

    workspace = _workspace(tmp_path)
    sdk = tmp_path / "sdk"
    (sdk / "bin").mkdir(parents=True)
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    argv = [f"PATH+={sdk / 'bin'}", "python", "-c", "pass"]
    card = _card(" ".join(argv), read_roots=[str(sdk)])
    # Task creation accepts the row ...
    assert task_scope_contract.creation_scope_refusal(tmp_path, card) is None

    # ... and so does the host stage once it is handed the card's read_roots.
    read_roots = validation_row_env.lane_read_roots(workspace, card)
    tokens, env = host_validation_stage.validation_command(
        workspace, argv, scratch, read_roots=read_roots
    )
    assert not validation_row_env.ASSIGNMENT_TOKEN_RE.match(tokens[0])
    assert _path_entries(env)[0] == str((sdk / "bin").resolve())

    # Without them the same row is refused, naming the cause.
    with pytest.raises(worker_workspace.WorkspaceError, match="path_outside_roots"):
        host_validation_stage.validation_command(workspace, argv, scratch)

    # The runner forwards its bound read_roots to validation_command.
    runner = host_validation_stage.host_runner(workspace, scratch)
    assert isinstance(runner, host_validation_stage.HostRunner)
    assert runner.read_roots == ()
    refused = runner(argv, workspace.path)
    assert "path_outside_roots" in refused["argv_error"]
    runner.read_roots = read_roots
    check = (
        "import os,sys; first = os.environ['PATH'].split(os.pathsep)[0]; "
        f"sys.exit(os.path.normcase(first) != os.path.normcase({str((sdk / 'bin').resolve())!r}))"
    )
    row = runner([f"PATH+={sdk / 'bin'}", "python", "-c", check], workspace.path)
    assert row["returncode"] == 0, row
    assert row["row_env"]["names"] == ["PATH"]


@pytest.mark.parametrize(
    "name",
    ["QT_PLUGIN_PATH", "QT_QPA_PLATFORM_PLUGIN_PATH", "QT_QML_IMPORT_PATH", "QT_OPENGL_DLL"],
)
def test_path_valued_qt_loader_variables_are_refused_by_name(tmp_path: Path, name: str) -> None:
    """Defect 3: ``QT_*`` must not admit a plugin-loader search path."""

    reason = f"validation_env_assignment_not_supported:{name}:path_valued_forbidden"
    assert validation_row_env.name_refusal(name) == "path_valued_forbidden"
    with pytest.raises(validation_row_env.RowEnvError) as caught:
        validation_row_env.split_leading_assignments([f"{name}={tmp_path}", "python", "-V"])
    assert caught.value.name == name and caught.value.reason == reason

    refusal = task_scope_contract.creation_scope_refusal(
        tmp_path, _card(f"{name}={tmp_path} python -V")
    )
    assert refusal is not None and refusal["name"] == name
    assert refusal["stderr"].endswith(f"{name}:path_valued_forbidden")
    with pytest.raises(worker_workspace.WorkspaceError, match="path_valued_forbidden"):
        worker_workspace.parse_validation_command(f"{name}=plugins python3 x.py")
    with pytest.raises(host_validation_stage.HostStageError, match="path_valued_forbidden"):
        host_validation_stage._commands([[f"{name}=plugins", "pytest", "-q"]])
    # The non-path Qt switches the hosted report needs stay allowlisted.
    assert validation_row_env.name_refusal("QT_QPA_PLATFORM") is None
    assert validation_row_env.name_refusal("QT_QUICK_BACKEND") is None
