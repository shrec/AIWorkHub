"""NF-2026-03051: ``project_context.blind`` is settable through the MCP task surface."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from aiworkhub import core, needfix_store, project_context, task_store, worker_ai_tools_mcp


def _ready_create_repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    task_store.initialize_repository(repo)
    monkeypatch.setenv("AIWORKHUB_REPO_ROOT", str(repo.resolve()))
    monkeypatch.setenv("AIWORKHUB_REPO", str(repo.resolve()))
    monkeypatch.setattr(core, "_canonical_write_gate", lambda *args, **kwargs: None)
    monkeypatch.setattr(
        core, "_verify_coordinator_capability", lambda *args, **kwargs: (True, "")
    )
    monkeypatch.setattr(
        core,
        "_claude_manager_identity",
        lambda: {
            "provider": "claude",
            "session_id": "01234567-89ab-4def-8123-456789abcdef",
            "route_state": "verified",
        },
    )
    monkeypatch.setattr(core, "_PROCESS_REPO_ROOT_OVERRIDE", repo.resolve())
    return repo


def _create(task_id: str, **extra: object) -> dict[str, object]:
    from aiworkhub import server, task_templates

    expanded = task_templates.expand_template(
        "implementation_with_tests",
        production_paths=["src/mod.py"],
        test_paths=["tests/test_mod.py"],
    )
    return server.aiworkhub_task_create(
        task_id=task_id,
        title="Blind flag surface",
        runner="codex_worker_nf03051",
        topic="task_mcp",
        objective=expanded["objective"],
        acceptance=["the card carries project_context.blind"],
        allowed_writes=expanded["allowed_writes"],
        required_outputs=expanded["required_outputs"],
        validation=expanded["validation"],
        validation_roles=expanded["validation_roles"],
        read_first=expanded["read_first"],
        work_kind="generic",
        **extra,  # type: ignore[arg-type]
    )


def test_blind_true_is_stored_and_the_worker_side_guard_sees_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _ready_create_repo(tmp_path, monkeypatch)
    created = _create("TASK_NF03051_BLIND", blind=True)
    assert created["ok"] is True, created.get("stderr")
    stored = task_store.get_task(repo, "TASK_NF03051_BLIND")
    assert stored is not None and stored["project_context"]["blind"] is True
    contract = project_context._validate_contract(stored)
    assert contract is not None and contract["blind"] is True
    result = project_context.collect_project_context(repo, stored)
    assert result is not None
    assert result.metadata["blind_context_suppressed"] is True
    assert result.worker_session_topic == worker_ai_tools_mcp.BLIND_CARD_SESSION_TOPIC
    # A same-id retry with the same flag is the same create, not a conflict.
    assert _create("TASK_NF03051_BLIND", blind=True)["ok"] is True


def test_omitted_blind_stays_false(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _ready_create_repo(tmp_path, monkeypatch)
    for task_id, extra in (
        ("TASK_NF03051_PLAIN", {}),
        ("TASK_NF03051_FALSE", {"blind": False}),
    ):
        created = _create(task_id, **extra)
        assert created["ok"] is True, created.get("stderr")
        stored = task_store.get_task(repo, task_id)
        assert stored is not None
        assert stored["project_context"].get("blind", False) is False
        contract = project_context._validate_contract(stored)
        assert contract is not None and not contract.get("blind")


@pytest.mark.parametrize("bad", ["true", "yes", 1, 0, [], {}])
def test_non_boolean_blind_is_refused_by_name(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, bad: object
) -> None:
    repo = _ready_create_repo(tmp_path, monkeypatch)
    refused = _create("TASK_NF03051_BAD", blind=bad)
    assert refused["ok"] is False
    assert "project_context.blind_must_be_bool" in json.dumps(refused)
    assert task_store.get_task(repo, "TASK_NF03051_BAD") is None


def test_needfix_task_plan_carries_blind_like_task_create(tmp_path: Path) -> None:
    assert needfix_store.validate_task_plan({"blind": True}) == {"blind": True}
    assert "blind" not in needfix_store.validate_task_plan({"runner": "codex"})
    for bad in ("true", 1, None):
        with pytest.raises(needfix_store.NeedFixValidationError, match="blind"):
            needfix_store.validate_task_plan({"blind": bad})
    needfix_store.initialize_repository(tmp_path)
    record = needfix_store.add_needfix(tmp_path, title="t", description="d", status="accepted")
    plan = {
        "runner": "codex",
        "allowed_writes": ["src/a.py"],
        "required_outputs": ["src/a.py"],
        "blind": True,
    }
    card = needfix_store.normalize_task_plan(
        needfix_store.get_needfix(tmp_path, record["id"]), plan
    )
    assert card["blind"] is True
