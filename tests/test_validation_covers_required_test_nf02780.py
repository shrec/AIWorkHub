"""NF-2026-02780: create_task appends a pytest row for every required test no row runs."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

SRC = Path(__file__).resolve().parents[1] / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from aiworkhub import core, task_store, task_templates  # noqa: E402

TEST_PATH = "tests/test_x.py"
APPENDED = f"python -m pytest -q {TEST_PATH}"
GIT_CHECK = "git diff --check"


def test_uncovered_required_test_appends_pytest_row_and_generic_role() -> None:
    commands, roles, appended = task_templates.with_required_test_validation(
        [TEST_PATH], [GIT_CHECK], ["generic"]
    )
    assert commands == [GIT_CHECK, APPENDED]
    assert roles == ["generic", "generic"]
    assert appended == [APPENDED]


def test_without_roles_no_role_is_invented() -> None:
    commands, roles, appended = task_templates.with_required_test_validation(
        [TEST_PATH], [GIT_CHECK], []
    )
    assert commands == [GIT_CHECK, APPENDED]
    assert roles == []
    assert appended == [APPENDED]


@pytest.mark.parametrize(
    "row",
    [
        f"python -m pytest -q {TEST_PATH}",
        f"python -m pytest -q {TEST_PATH}::test_case",
        "python -m pytest -q tests\\test_x.py",
        "python -m pytest -q tests/",
        "python -m pytest -q tests",
        "python -m pytest -q ./tests/test_x.py",
    ],
)
def test_covering_row_appends_nothing(row: str) -> None:
    commands, roles, appended = task_templates.with_required_test_validation(
        [TEST_PATH], [row], ["regression"]
    )
    assert commands == [row]
    assert roles == ["regression"]
    assert appended == []


@pytest.mark.parametrize(
    "output",
    [
        "src/aiworkhub/x.py",
        "tests/helper.py",
        "tests/test_x.txt",
        "tests/test_*.py",
        "docs/tests/test_x.py",
        "test_x.py",
    ],
)
def test_non_test_output_appends_nothing(output: str) -> None:
    commands, roles, appended = task_templates.with_required_test_validation(
        [output], [GIT_CHECK], ["generic"]
    )
    assert (commands, roles, appended) == ([GIT_CHECK], ["generic"], [])


def test_sibling_test_file_row_does_not_cover() -> None:
    commands, _roles, appended = task_templates.with_required_test_validation(
        [TEST_PATH], ["python -m pytest -q tests/test_x_other.py"], []
    )
    assert appended == [APPENDED]
    assert commands[-1] == APPENDED


def test_misaligned_roles_are_left_for_normalization() -> None:
    commands, roles, appended = task_templates.with_required_test_validation(
        [TEST_PATH], [GIT_CHECK], ["generic", "generic"]
    )
    assert (commands, roles, appended) == ([GIT_CHECK], ["generic", "generic"], [])


def test_nested_test_and_duplicate_outputs_append_once_each() -> None:
    nested = "tests/sub/test_y.py"
    commands, _roles, appended = task_templates.with_required_test_validation(
        [TEST_PATH, nested, TEST_PATH], [GIT_CHECK], []
    )
    assert appended == [APPENDED, f"python -m pytest -q {nested}"]
    assert commands == [GIT_CHECK, *appended]


@pytest.fixture
def writable_repo(tmp_path, monkeypatch):
    root = tmp_path / "repo"
    root.mkdir()
    assert task_store.initialize_repository(root)["ok"]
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
    fields = {
        "task_id": task_id,
        "title": "Auto-append required test validation",
        "runner": "claude_worker",
        "topic": "coding",
        "objective": "Run the new test.",
        "acceptance": ["The new test is executed."],
        "allowed_writes": [TEST_PATH],
        "required_outputs": [TEST_PATH],
        "validation": [GIT_CHECK],
        "custom_template_escape": "audited_custom_unclassified",
    }
    fields.update(overrides)
    return core.create_task(**fields)


def test_create_task_stores_and_reports_appended_row(writable_repo) -> None:
    result = _create("TASK_NF02780_APPEND")
    assert result["ok"] is True, result
    assert result["validation_auto_appended"] == [APPENDED]
    stored = task_store.get_task(writable_repo, "TASK_NF02780_APPEND")
    assert stored is not None
    assert stored["validation"] == [GIT_CHECK, APPENDED]


def test_create_task_keeps_roles_aligned(writable_repo) -> None:
    result = _create("TASK_NF02780_ROLES", validation_roles=["generic"])
    assert result["ok"] is True, result
    assert result["validation_auto_appended"] == [APPENDED]
    stored = task_store.get_task(writable_repo, "TASK_NF02780_ROLES")
    assert stored is not None
    assert stored["validation"] == [GIT_CHECK, APPENDED]
    assert len(stored["validation_roles"]) == len(stored["validation"])


def test_create_task_with_covering_row_has_no_reply_key(writable_repo) -> None:
    covering = f"python -m pytest -q {TEST_PATH}::test_case"
    result = _create("TASK_NF02780_COVERED", validation=[covering])
    assert result["ok"] is True, result
    assert "validation_auto_appended" not in result
    stored = task_store.get_task(writable_repo, "TASK_NF02780_COVERED")
    assert stored is not None
    assert stored["validation"] == [covering]
