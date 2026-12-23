"""NF-2026-00529: task_create refuses an immutable_inputs entry that is not a workspace input.

A provenance marker such as ``canonical_head=<sha>`` was accepted at create and
then blocked the worker at launch with ``workspace_required_input_missing``.
``task_create`` now refuses it with ``immutable_inputs_invalid:<entry>:<reason>``.
"""
from __future__ import annotations

import os
import stat
import sys
from pathlib import Path

import pytest

SRC = Path(__file__).resolve().parents[1] / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from aiworkhub import core, core_task_create, task_store  # noqa: E402

_CLAUDE_IDENTITY = {
    "provider": "claude",
    "session_id": "019f5097-6dbe-7172-870a-945afc5f3bfa",
    "window_id": "claude_vscode_4242",
}


@pytest.fixture
def coord(tmp_path, monkeypatch):
    root = tmp_path / "repo"
    root.mkdir()
    assert task_store.initialize_repository(root)["ok"]
    (root / "src" / "aiworkhub").mkdir(parents=True)
    (root / "tests").mkdir()
    (root / "src" / "aiworkhub" / "widget.py").write_text("x = 1\n", encoding="utf-8")
    (root / "tests" / "test_widget.py").write_text("def test_x(): pass\n", encoding="utf-8")
    monkeypatch.setenv("AIWORKHUB_REPO", str(root))
    monkeypatch.setenv("AIWORKHUB_ALLOW_WRITES", "1")
    token = tmp_path / "coordinator.token"
    token.write_text("coord-token\n", encoding="utf-8")
    os.chmod(token, stat.S_IRUSR | stat.S_IWUSR)
    monkeypatch.setenv("BITNN_TASKCTL_COORDINATOR_TOKEN_FILE", str(token))
    monkeypatch.setenv("BITNN_TASKCTL_COORDINATOR_TOKEN", "coord-token")
    monkeypatch.setattr(core, "_claude_manager_identity", lambda: dict(_CLAUDE_IDENTITY))
    return root


def _create(**overrides):
    kwargs = dict(
        task_id="T_IMMUTABLE_INPUTS",
        title="immutable inputs card",
        runner="claude_coding",
        topic="coding",
        objective="change the widget",
        acceptance=["it works"],
        allowed_writes=["src/aiworkhub/widget.py"],
        required_outputs=["src/aiworkhub/widget.py"],
        validation=["python3 -m pytest -q tests/test_widget.py"],
        callback_required=False,
        custom_template_escape="audited_custom_unclassified",
    )
    kwargs.update(overrides)
    return core.create_task(**kwargs)


def test_provenance_marker_is_refused_and_no_card_is_created(coord):
    result = _create(immutable_inputs=["canonical_head=0123abcd"])
    assert result["ok"] is False
    assert result["stderr"].startswith(
        "immutable_inputs_invalid:canonical_head=0123abcd:not_a_repository_path"
    )
    assert result["immutable_inputs_invalid"][0]["entry"] == "canonical_head=0123abcd"
    assert task_store.get_task(coord, "T_IMMUTABLE_INPUTS") is None


@pytest.mark.parametrize(
    "entry,reason",
    [
        ("/etc/passwd", "not_repository_relative"),
        ("C:/Windows/win.ini", "not_repository_relative"),
        ("C:\\Windows\\win.ini", "not_repository_relative"),
        ("../outside.txt", "escapes_repository"),
        ("src/../../outside.txt", "escapes_repository"),
        ("src/aiworkhub/absent.py", "missing_in_repo_and_not_produced_by_card"),
    ],
)
def test_non_workspace_entries_are_refused_with_entry_and_reason(coord, entry, reason):
    result = _create(immutable_inputs=[entry])
    assert result["ok"] is False
    assert result["stderr"].startswith(f"immutable_inputs_invalid:{entry}:{reason}"), result
    assert task_store.get_task(coord, "T_IMMUTABLE_INPUTS") is None


def test_existing_file_and_declared_output_stay_creatable(coord):
    result = _create(
        immutable_inputs=["tests/test_widget.py", "src/aiworkhub/new_module.py"],
        allowed_writes=["src/aiworkhub/widget.py", "src/aiworkhub/new_module.py"],
        required_outputs=["src/aiworkhub/widget.py"],
    )
    assert result["ok"] is True, result


def test_dependency_produced_input_is_creatable_only_with_depends_on(coord):
    refused = _create(immutable_inputs=["evidence/produced_by_sibling.json"])
    assert refused["ok"] is False
    assert refused["stderr"].startswith("immutable_inputs_invalid:evidence/produced_by_sibling.json:")
    first = _create(task_id="T_PRODUCER")
    assert first["ok"] is True, first
    result = _create(
        task_id="T_CONSUMER",
        depends_on=["T_PRODUCER"],
        immutable_inputs=["evidence/produced_by_sibling.json"],
    )
    assert result["ok"] is True, result


def test_dependency_does_not_excuse_a_provenance_marker(coord):
    first = _create(task_id="T_PRODUCER")
    assert first["ok"] is True, first
    result = _create(
        task_id="T_CONSUMER", depends_on=["T_PRODUCER"], immutable_inputs=["canonical_head=abc"]
    )
    assert result["ok"] is False
    assert result["stderr"].startswith("immutable_inputs_invalid:canonical_head=abc:")


def test_the_one_checker_is_shared_by_every_create_path(coord):
    # Template, direct and needfix cards all reach core.create_task, which owns
    # the check; core and core_task_create expose the identical function.
    assert core.create_task is core_task_create.create_task
    assert core_task_create.immutable_input_violations(
        coord, ["canonical_head=abc", "tests/test_widget.py"], [], False
    ) == [("canonical_head=abc", "not_a_repository_path:contains_equals")]
