"""NF-2026-03091: ``read_first`` is a reading hint for ``custom_validation`` cards.

``custom_validation`` keeps a declared ``read_first`` as declared and stores the
template's own list when it is omitted. The stored card must still authenticate
the way launch re-expands it, and an edit made after creation must not.
"""

from __future__ import annotations

import copy
import re
import sys
from pathlib import Path
from typing import Any

import pytest

_SRC = Path(__file__).resolve().parents[1] / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from aiworkhub import core, server, task_store, task_templates  # noqa: E402
from aiworkhub.task_templates import (  # noqa: E402
    CALLER_VALIDATION_TEMPLATE_NAME,
    TaskTemplateError,
    classify_task_card,
)

WRITES = ["pkg/mod.py", "tests/test_mod.py"]
VALIDATION = ["python -m pytest -q tests/test_mod.py"]
_OMITTED = "omitted"

_READ_FIRST_VARIANTS: list[Any] = [
    _OMITTED,
    ["pkg/mod.py"],
    ["tests/test_mod.py"],
    ["pkg/mod.py", "tests/test_mod.py", "README.md"],
    [],
]


def _expansion() -> dict[str, Any]:
    return task_templates.expand_template(
        CALLER_VALIDATION_TEMPLATE_NAME,
        production_paths=list(WRITES),
        mandatory_changed_outputs=list(WRITES),
        validation=list(VALIDATION),
        work_kind="generic",
    )


def _classify(read_first: Any) -> dict[str, Any]:
    expanded = _expansion()
    fields: dict[str, Any] = {
        "allowed_writes": list(WRITES),
        "required_outputs": list(WRITES),
        "validation": list(VALIDATION),
        "validation_roles": list(expanded["validation_roles"]),
        "work_kind": "generic",
    }
    if read_first != _OMITTED:
        fields["read_first"] = list(read_first)
    return dict(classify_task_card(**fields))


def _label(variant: Any) -> str:
    return variant if variant == _OMITTED else ",".join(variant) or "empty"


@pytest.mark.parametrize("variant", _READ_FIRST_VARIANTS, ids=_label)
def test_python_card_classifies_as_custom_validation(variant: Any) -> None:
    provenance = _classify(variant)
    baseline = _classify(list(WRITES))
    assert provenance["template_name"] == CALLER_VALIDATION_TEMPLATE_NAME
    # Identity is the template's, never a function of read_first.
    for field in ("template_full_id", "definition_digest", "classification_reason"):
        assert provenance[field] == baseline[field]
    stored = provenance["expanded_contract"]["read_first"]
    if variant in (_OMITTED, []):
        assert stored == _expansion()["read_first"] == WRITES
    else:
        assert stored == variant


def test_exact_pair_keeps_its_previous_identity() -> None:
    provenance = _classify(list(WRITES))
    assert provenance["classification_reason"] == "compatible_caller_supplied_validation"


@pytest.mark.parametrize("variant", _READ_FIRST_VARIANTS, ids=_label)
def test_classified_card_authenticates_and_edit_is_refused(variant: Any) -> None:
    provenance = _classify(variant)
    card = dict(provenance["expanded_contract"])
    card["template_provenance"] = dict(provenance)
    assert task_templates._authenticated_current_provenance(card) is not None
    assert task_templates.authenticated_template_name(card) == (
        CALLER_VALIDATION_TEMPLATE_NAME
    )
    edited = copy.deepcopy(card)
    edited["read_first"] = [*card["read_first"], "docs/elsewhere.md"]
    assert task_templates._authenticated_current_provenance(edited) is None
    assert task_templates.authenticated_template_name(edited) is None
    emptied = copy.deepcopy(card)
    emptied["read_first"] = []
    assert task_templates._authenticated_current_provenance(emptied) is None


def test_other_fields_stay_strict() -> None:
    expanded = _expansion()
    base: dict[str, Any] = {
        "allowed_writes": list(WRITES),
        "required_outputs": list(WRITES),
        "validation": list(VALIDATION),
        "validation_roles": list(expanded["validation_roles"]),
        "read_first": ["README.md"],
    }
    with pytest.raises(TaskTemplateError, match="^template_unclassified"):
        classify_task_card(**{**base, "required_outputs": ["pkg/mod.py"]}, read_only=True)
    with pytest.raises(TaskTemplateError, match="^template_unclassified"):
        classify_task_card(**{**base, "validation_roles": ["not_a_role"]})
    with pytest.raises(TaskTemplateError, match="^template_unclassified"):
        classify_task_card(**{**base, "allowed_writes": ["pkg/mod.py"]})


@pytest.mark.parametrize(
    "writes,validation",
    [
        (["src/main.cpp", "CMakeLists.txt"], ["cmake --build build"]),
        (["pkg/mod.py", "tests/test_mod.py"], ["cmake --build build"]),
    ],
)
def test_non_python_cards_keep_their_declared_read_first(
    writes: list[str], validation: list[str]
) -> None:
    provenance = classify_task_card(
        allowed_writes=writes,
        required_outputs=writes[:1],
        validation=validation,
        validation_roles=["generic"],
        read_first=["docs/unrelated.md"],
    )
    assert provenance["template_name"] == CALLER_VALIDATION_TEMPLATE_NAME
    assert provenance["expanded_contract"]["read_first"] == ["docs/unrelated.md"]
    card = dict(provenance["expanded_contract"])
    card["template_provenance"] = dict(provenance)
    assert task_templates._authenticated_current_provenance(card) is not None


def test_refusal_names_expected_list_within_cap() -> None:
    card = {
        "allowed_writes": ["src/odd.txt"],
        "required_outputs": ["src/odd.txt"],
        "validation": ["python -m pytest -q tests/test_missing.py"],
        "work_kind": "generic",
    }
    with pytest.raises(TaskTemplateError) as excinfo:
        classify_task_card(**card)
    message = str(excinfo.value)
    match = re.match(
        r"^template_unclassified:no registered template matched; closest "
        r"(?P<template>\S+): (?P<field>\S+) differs"
        r"(?: \(expected (?P<expected>.+)\))?; or pass "
        r"custom_template_escape='audited_custom_unclassified'$",
        message,
    )
    assert match is not None, message
    assert match.group("field") == "validation_roles"
    assert match.group("expected") == '["generic"]'
    assert len(message.encode("utf-8")) <= 512


def test_refusal_with_long_expected_list_stays_bounded() -> None:
    paths = [f"docs/{'x' * 40}_{index}.txt" for index in range(30)]
    with pytest.raises(TaskTemplateError) as excinfo:
        classify_task_card(
            allowed_writes=paths,
            required_outputs=paths[:1],
            validation=["python -m pytest -q tests/test_missing.py"],
            work_kind="generic",
        )
    message = str(excinfo.value)
    assert len(message.encode("utf-8")) <= 512
    assert "(expected [" in message
    assert message.endswith("custom_template_escape='audited_custom_unclassified'")


def _patch_create(monkeypatch: pytest.MonkeyPatch, repo: Path) -> None:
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


def _ready_repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    task_store.initialize_repository(repo)
    (repo / "README.md").write_text("readme\n", encoding="utf-8")
    _patch_create(monkeypatch, repo)
    return repo


def _create(task_id: str, read_first: Any) -> dict[str, Any]:
    expanded = _expansion()
    kwargs: dict[str, Any] = {
        "task_id": task_id,
        "title": "Advisory read_first",
        "runner": "codex_worker_nf3091",
        "topic": "task_templates",
        "objective": "Exercise an ordinary Python card",
        "acceptance": ["card classifies"],
        "allowed_writes": list(WRITES),
        "required_outputs": list(WRITES),
        "validation": list(VALIDATION),
        "validation_roles": list(expanded["validation_roles"]),
        "work_kind": "generic",
    }
    if read_first != _OMITTED:
        kwargs["read_first"] = list(read_first)
    return server.aiworkhub_task_create(**kwargs)


@pytest.mark.parametrize("index", range(len(_READ_FIRST_VARIANTS)))
def test_created_card_authenticates_as_launch_does(
    index: int, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    variant = _READ_FIRST_VARIANTS[index]
    repo = _ready_repo(tmp_path, monkeypatch)
    task_id = f"TASK_NF3091_{index}"
    result = _create(task_id, variant)
    assert result["ok"] is True, result
    assert result["template_provenance"]["template_name"] == (
        CALLER_VALIDATION_TEMPLATE_NAME
    )
    stored = task_store.get_task(repo, task_id)
    assert stored is not None
    if variant in (_OMITTED, []):
        assert stored["read_first"] == WRITES
    else:
        assert stored["read_first"] == variant
    assert task_templates._authenticated_current_provenance(stored) is not None
    assert task_templates.authenticated_template_name(stored) == (
        CALLER_VALIDATION_TEMPLATE_NAME
    )
    # The same card with read_first changed outside the amendment path.
    tampered = copy.deepcopy(stored)
    tampered["read_first"] = [*stored["read_first"], "README.md"]
    assert task_templates._authenticated_current_provenance(tampered) is None
    # An identical retry reconciles instead of conflicting.
    retry = _create(task_id, variant)
    assert retry["ok"] is True, retry
    assert retry.get("created") is False or retry.get("receipt_state") in {
        "existing_identical",
        "reconciled",
    }


@pytest.mark.parametrize(
    "entry", ["/etc/passwd", "../outside.md", ".git/config", ".aiworkhub/runtime/x.md"]
)
def test_invalid_read_first_entries_are_still_refused(
    entry: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _ready_repo(tmp_path, monkeypatch)
    result = _create("TASK_NF3091_BAD", ["pkg/mod.py", entry])
    assert result["ok"] is not True, result
    assert task_store.get_task(repo, "TASK_NF3091_BAD") is None
