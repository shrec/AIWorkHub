"""NF-2026-03068: Flutter/Dart cards are winnable on a Windows host.

flutter and dart cannot start in the Windows AppContainer, so their checks
belong in ``host_commands`` (run by the coordinator on the full candidate tree
before accept):

1. a writable card with non-empty ``host_commands`` and no ``validation`` is
   created and stamped ``validation_exemption=host_commands_only``; neither
   field, or ``host_sweep`` alone, is refused exactly as before;
2. on a Windows host a flutter/dart validation row is refused at create by
   index and head, naming the argv to move; elsewhere it is accepted;
3. the ``dart_flutter_with_tests`` template puts its two rows in
   ``host_commands`` on a Windows host, and both stored layouts re-authenticate;
4. accept of such a card still requires a passed host stage
   (``host_validation_stage.accept_gate``), with no second gate.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

_SRC = Path(__file__).resolve().parents[1] / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from aiworkhub import core, dart_project, host_validation_stage, task_store, task_templates  # noqa: E402
from aiworkhub.task_templates import (  # noqa: E402
    DART_FLUTTER_TEMPLATE_NAME,
    VALIDATION_EXEMPTION_HOST_COMMANDS_ONLY,
    VALIDATION_EXEMPTION_READ_ONLY,
    TaskTemplateError,
    classify_task_card,
    expand_template,
    resolve_validation_exemption,
    template_provenance_payload,
    windows_sandbox_unsupported_row,
)

HOST_PYTEST = [["python", "-m", "pytest", "-q", "tests/test_example.py"]]
DART_WRITES = ["lib/main.dart", "test/widget_test.dart"]
FLUTTER_ARGV = [["flutter", "analyze"], ["flutter", "test"]]
ESCAPE = "audited_custom_unclassified"


@pytest.fixture
def repo(tmp_path, monkeypatch):
    root = tmp_path / "repo"
    root.mkdir()
    assert task_store.initialize_repository(root)["ok"]
    for relative in ("src/example.py", "tests/test_example.py", "tools/dart_check.py"):
        target = root / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("VALUE = 1\n", encoding="utf-8")
    monkeypatch.setenv("AIWORKHUB_REPO", str(root))
    monkeypatch.setenv("AIWORKHUB_ALLOW_WRITES", "1")
    monkeypatch.setattr(
        core,
        "_claude_manager_identity",
        lambda: {
            "provider": "claude",
            "session_id": "5be44029-03da-4683-aae3-c68ecb07b1a4",
            "window_id": "claude_vscode_123",
        },
    )
    return root


def _create(task_id: str, **overrides):
    kwargs = {
        "task_id": task_id,
        "title": "Host-measured change",
        "runner": "claude_worker",
        "topic": "coding",
        "objective": "Change the module; the coordinator measures it on the host.",
        "acceptance": ["The host stage passes."],
        "allowed_writes": ["src/example.py"],
        "required_outputs": ["src/example.py"],
        "custom_template_escape": ESCAPE,
    }
    kwargs.update(overrides)
    return core.create_task(**kwargs)


def _card(result) -> dict:
    assert result["ok"] is True, result
    return json.loads(result["stdout"])


# --- 1. host_commands_only ---------------------------------------------------


@pytest.mark.parametrize("windows_host", [False, True])
def test_writable_card_with_host_commands_and_no_validation_is_created(repo, windows_host):
    card = _card(
        _create("TASK_HOST_ONLY", host_commands=HOST_PYTEST, windows_host=windows_host)
    )
    assert card["validation"] == []
    assert card["host_commands"] == HOST_PYTEST
    assert card["validation_exemption"] == VALIDATION_EXEMPTION_HOST_COMMANDS_ONLY
    assert host_validation_stage.card_requests_host_stage(card)


def test_card_with_neither_validation_nor_host_commands_is_refused_as_today(repo):
    result = _create("TASK_NEITHER")
    assert result["ok"] is False
    assert result["stderr"] == "code_task_validation_required"
    assert task_store.get_task(repo, "TASK_NEITHER") is None


def test_host_sweep_alone_does_not_qualify(repo):
    result = _create(
        "TASK_SWEEP_ONLY",
        host_sweep={"tests": ["tests/test_example.py::test_a"], "processes": 1},
    )
    assert result["ok"] is False
    assert result["stderr"] == "code_task_validation_required"
    assert task_store.get_task(repo, "TASK_SWEEP_ONLY") is None


def test_resolve_validation_exemption_host_commands_contract():
    writable = {"read_only": False, "allowed_writes": ["src/x.py"], "required_outputs": ["src/x.py"]}
    assert (
        resolve_validation_exemption(validation=[], host_commands=HOST_PYTEST, **writable)
        == VALIDATION_EXEMPTION_HOST_COMMANDS_ONLY
    )
    assert (
        resolve_validation_exemption(
            validation=[],
            host_commands=HOST_PYTEST,
            declared=VALIDATION_EXEMPTION_HOST_COMMANDS_ONLY,
            **writable,
        )
        == VALIDATION_EXEMPTION_HOST_COMMANDS_ONLY
    )
    # Declared validation still needs no exemption, host_commands or not.
    assert (
        resolve_validation_exemption(
            validation=["python -m pytest -q tests/test_x.py"],
            host_commands=HOST_PYTEST,
            **writable,
        )
        is None
    )
    for absent in (None, [], ()):
        with pytest.raises(TaskTemplateError, match="^validation_required$"):
            resolve_validation_exemption(validation=[], host_commands=absent, **writable)
        with pytest.raises(TaskTemplateError, match="^validation_exemption_precondition_unmet$"):
            resolve_validation_exemption(
                validation=[],
                host_commands=absent,
                declared=VALIDATION_EXEMPTION_HOST_COMMANDS_ONLY,
                **writable,
            )
    # A read-only card keeps its own token.
    assert (
        resolve_validation_exemption(
            validation=[],
            read_only=True,
            allowed_writes=[],
            required_outputs=[],
            host_commands=HOST_PYTEST,
        )
        == VALIDATION_EXEMPTION_READ_ONLY
    )
    assert task_templates.VALIDATION_EXEMPTIONS == (
        VALIDATION_EXEMPTION_READ_ONLY,
        VALIDATION_EXEMPTION_HOST_COMMANDS_ONLY,
    )


# --- 2. flutter/dart rows on a Windows host -----------------------------------


@pytest.mark.parametrize(
    ("rows", "index", "head", "argv"),
    [
        (["flutter analyze"], 0, "flutter", ["flutter", "analyze"]),
        (["python -m pytest -q tests/test_x.py", "dart test"], 1, "dart", ["dart", "test"]),
        (["flutter.bat test"], 0, "flutter", ["flutter.bat", "test"]),
        (["PUB_CACHE=.pub flutter test"], 0, "flutter", ["PUB_CACHE=.pub", "flutter", "test"]),
        (["cmd /c flutter analyze"], 0, "flutter", ["cmd", "/c", "flutter", "analyze"]),
        (
            ["C:\\sdk\\flutter\\bin\\flutter.bat analyze"],
            0,
            "flutter",
            ["C:\\sdk\\flutter\\bin\\flutter.bat", "analyze"],
        ),
    ],
)
def test_windows_host_refuses_flutter_and_dart_rows_by_head(rows, index, head, argv):
    refusal = windows_sandbox_unsupported_row(rows, windows_host=True)
    assert refusal is not None
    assert refusal["reason"] == f"validation_row_unsupported_in_windows_sandbox:{index}:{head}"
    assert refusal["row"] == {"index": index, "head": head, "command": rows[index]}
    assert refusal["move_to_host_commands"]["argv"] == argv
    assert "host_commands" in refusal["move_to_host_commands"]["instruction"]
    # Off Windows the same rows are accepted as today.
    assert windows_sandbox_unsupported_row(rows, windows_host=False) is None


@pytest.mark.parametrize(
    "rows",
    [
        ["python tools/dart_check.py"],
        ["python -m pytest -q tests/test_flutter_widgets.py"],
        ["python -m pytest -q -k dart tests/test_x.py"],
        ["node scripts/flutter.js"],
        [],
    ],
)
def test_an_argument_or_path_containing_the_word_is_not_a_head(rows):
    assert windows_sandbox_unsupported_row(rows, windows_host=True) is None


def test_windows_create_refuses_flutter_row_naming_the_argv_to_move(repo):
    result = _create(
        "TASK_WIN_FLUTTER",
        allowed_writes=list(DART_WRITES),
        required_outputs=list(DART_WRITES),
        validation=["flutter analyze", "flutter test"],
        windows_host=True,
    )
    assert result["ok"] is False
    assert result["stderr"] == "validation_row_unsupported_in_windows_sandbox:0:flutter"
    assert result["unsupported_validation_row"]["head"] == "flutter"
    assert result["move_to_host_commands"]["argv"] == ["flutter", "analyze"]
    assert task_store.get_task(repo, "TASK_WIN_FLUTTER") is None


def test_non_windows_create_accepts_flutter_rows_as_today(repo):
    card = _card(
        _create(
            "TASK_POSIX_FLUTTER",
            allowed_writes=list(DART_WRITES),
            required_outputs=list(DART_WRITES),
            validation=["flutter analyze", "flutter test"],
            windows_host=False,
        )
    )
    assert card["validation"] == ["flutter analyze", "flutter test"]
    assert not card.get("validation_exemption")
    assert "host_commands" not in card


@pytest.mark.parametrize("windows_host", [False, True])
def test_python_dart_check_row_is_accepted_everywhere(repo, windows_host):
    card = _card(
        _create(
            f"TASK_DART_CHECK_{int(windows_host)}",
            validation=["python tools/dart_check.py"],
            windows_host=windows_host,
        )
    )
    assert card["validation"] == ["python tools/dart_check.py"]


# --- 3. the dart_flutter_with_tests template ----------------------------------


def test_template_on_windows_host_moves_its_rows_to_host_commands():
    sandbox = expand_template(DART_FLUTTER_TEMPLATE_NAME, production_paths=DART_WRITES, windows_host=False)
    windows = expand_template(DART_FLUTTER_TEMPLATE_NAME, production_paths=DART_WRITES, windows_host=True)
    assert sandbox["validation"] == list(dart_project.FLUTTER_VALIDATION)
    assert "host_commands" not in sandbox
    assert windows["validation"] == []
    # NF-2026-03072: the roles stay those the sandbox layout gives the same two rows.
    assert windows["validation_roles"] == sandbox["validation_roles"]
    assert len(windows["validation_roles"]) == len(windows["host_commands"]) == 2
    assert windows["host_commands"] == FLUTTER_ARGV
    assert windows["host_commands"] == [command.split(" ") for command in dart_project.FLUTTER_VALIDATION]
    # Everything else is the same expansion.
    differing = {"validation", "validation_roles", "host_commands"}
    assert {k: v for k, v in windows.items() if k not in differing} == {
        k: v for k, v in sandbox.items() if k not in differing
    }
    # Every other template ignores the host.
    for windows_host in (False, True):
        docs = expand_template("docs_change", production_paths=["docs/PLAN.md"], windows_host=windows_host)
        assert docs["validation"] and "host_commands" not in docs


def test_host_default_is_the_platform_io_probe(monkeypatch):
    from aiworkhub import platform_io

    assert task_templates.resolve_windows_host() is platform_io.is_windows()
    monkeypatch.setattr(platform_io, "is_windows", lambda platform_name=None: True)
    assert task_templates.resolve_windows_host() is True
    monkeypatch.setattr(platform_io, "is_windows", lambda platform_name=None: False)
    assert task_templates.resolve_windows_host() is False
    assert task_templates.resolve_windows_host(True) is True
    assert task_templates.resolve_windows_host(False) is False
    with pytest.raises(TaskTemplateError, match="windows_host_must_be_bool"):
        task_templates.resolve_windows_host("nt")


def _persisted(card: dict) -> dict:
    return {
        key: card[key]
        for key in (
            "allowed_writes",
            "required_outputs",
            "validation",
            "validation_roles",
            "work_kind",
            "read_only",
            "read_first",
            "minimality_contract",
        )
    }


@pytest.mark.parametrize("windows_host", [False, True])
def test_both_stored_layouts_authenticate_on_any_host(windows_host):
    # The layout is read from the stored card, never from the host running the
    # check, so a card made before this change or on another platform (the
    # sandbox layout) and a Windows-host card both re-authenticate everywhere.
    card = expand_template(DART_FLUTTER_TEMPLATE_NAME, production_paths=DART_WRITES, windows_host=windows_host)
    provenance = template_provenance_payload(card, classification_reason="explicit_template")
    persisted = _persisted(card)
    assert classify_task_card(**persisted, template_provenance=provenance) == provenance
    # Without provenance the same card classifies to the Dart/Flutter template.
    classified = classify_task_card(**{k: v for k, v in persisted.items() if k != "minimality_contract"})
    assert classified["template_name"] == DART_FLUTTER_TEMPLATE_NAME
    # A layout swap is not the same contract.
    swapped = {**persisted, "validation": [] if not windows_host else list(dart_project.FLUTTER_VALIDATION)}
    swapped["validation_roles"] = [] if not windows_host else ["generic", "generic"]
    with pytest.raises(TaskTemplateError):
        classify_task_card(**swapped, template_provenance=provenance)


@pytest.mark.parametrize("windows_host", [False, True])
def test_template_card_is_creatable_on_each_host(repo, windows_host):
    card = expand_template(DART_FLUTTER_TEMPLATE_NAME, production_paths=DART_WRITES, windows_host=windows_host)
    provenance = template_provenance_payload(card, classification_reason="explicit_template")
    created = _card(
        _create(
            f"TASK_DART_TEMPLATE_{int(windows_host)}",
            allowed_writes=card["allowed_writes"],
            required_outputs=card["required_outputs"],
            read_first=card["read_first"],
            validation=card["validation"],
            validation_roles=card["validation_roles"],
            work_kind=card["work_kind"],
            task_type=card["task_type"],
            template_provenance=provenance,
            custom_template_escape=None,
            windows_host=windows_host,
            **({"host_commands": card["host_commands"]} if "host_commands" in card else {}),
        )
    )
    if windows_host:
        assert created["validation"] == []
        assert created["host_commands"] == FLUTTER_ARGV
        assert created["validation_exemption"] == VALIDATION_EXEMPTION_HOST_COMMANDS_ONLY
    else:
        assert created["validation"] == list(dart_project.FLUTTER_VALIDATION)
        assert "host_commands" not in created
        assert not created.get("validation_exemption")


def test_server_template_tool_forwards_the_windows_host_commands(monkeypatch):
    from aiworkhub import server

    captured: dict = {}

    def _record(**kwargs):
        captured.update(kwargs)
        return {"ok": False, "returncode": 2, "command": [], "stdout": "", "stderr": "recorded"}

    real_resolve = task_templates.resolve_windows_host
    monkeypatch.setattr(
        task_templates,
        "resolve_windows_host",
        lambda windows_host=None: True if windows_host is None else real_resolve(windows_host),
    )
    monkeypatch.setattr(server.core, "create_task", _record)
    tool = getattr(server.aiworkhub_task_create_from_template, "fn", server.aiworkhub_task_create_from_template)
    tool(
        task_id="TASK_SERVER_DART",
        title="Dart change",
        runner="claude_worker",
        topic="coding",
        objective="Change the widget.",
        acceptance=["Host stage passes."],
        template_id=DART_FLUTTER_TEMPLATE_NAME,
        production_paths=list(DART_WRITES),
    )
    assert captured["validation"] == []
    assert captured["host_commands"] == FLUTTER_ARGV


def test_windows_bugfix_template_card_carries_roles_aligned_with_host_commands(repo):
    # NF-2026-03072: on a host-commands-only card validation_roles align with
    # host_commands, so the bugfix card is created with reproduction and
    # regression covered (its measurement waits for the host stage).
    card = expand_template(
        DART_FLUTTER_TEMPLATE_NAME, production_paths=DART_WRITES, work_kind="bugfix", windows_host=True
    )
    assert len(card["validation_roles"]) == len(card["host_commands"])
    provenance = template_provenance_payload(card, classification_reason="explicit_template")
    created = _card(
        _create(
            "TASK_DART_BUGFIX_WIN",
            allowed_writes=card["allowed_writes"],
            required_outputs=card["required_outputs"],
            read_first=card["read_first"],
            validation=[],
            validation_roles=card["validation_roles"],
            work_kind="bugfix",
            task_type=card["task_type"],
            host_commands=card["host_commands"],
            template_provenance=provenance,
            custom_template_escape=None,
            windows_host=True,
        )
    )
    assert created["validation"] == []
    assert created["host_commands"] == FLUTTER_ARGV
    assert created["validation_roles"] == card["validation_roles"]
    assert created["validation_exemption"] == VALIDATION_EXEMPTION_HOST_COMMANDS_ONLY
    covered = {part for role in created["validation_roles"] for part in role.split("+")}
    assert {"reproduction", "regression"} <= covered


# --- 4. review/accept consumers -----------------------------------------------


def test_accept_requires_a_passed_host_stage(repo):
    card = _card(_create("TASK_HOST_ACCEPT", host_commands=HOST_PYTEST))
    request_id = "0123456789abcdef0123456789abcdef"
    assert host_validation_stage.accept_gate(repo, card, request_id) == "host_validation_stage_missing"
    result_path = host_validation_stage.stage_dir(repo, request_id) / host_validation_stage.RESULT_FILE
    result_path.parent.mkdir(parents=True, exist_ok=True)
    for state, refusal in (("failed", "host_validation_stage_failed"), ("error", "host_validation_stage_error")):
        result_path.write_text(json.dumps({"request_id": request_id, "state": state}), encoding="utf-8")
        assert host_validation_stage.accept_gate(repo, card, request_id) == refusal
    result_path.write_text(json.dumps({"request_id": request_id, "state": "passed"}), encoding="utf-8")
    assert host_validation_stage.accept_gate(repo, card, request_id) == ""


def test_accept_readiness_reads_the_exemption(repo):
    from aiworkhub.recipes import accept_readiness_bundle

    card = _card(_create("TASK_HOST_READINESS", host_commands=HOST_PYTEST))
    section, blockers = accept_readiness_bundle.validation_report(card, "")
    assert section["exempt"] is True
    assert section["declared_command_count"] == 0
    assert blockers == []
