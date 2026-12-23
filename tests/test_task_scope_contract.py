from __future__ import annotations

from aiworkhub import task_scope_contract


def test_conflict_label_names_both_fields_and_paths() -> None:
    row = {"field": "allowed_writes", "path": "docs/x.md", "forbidden": "docs/**"}
    assert task_scope_contract.conflict_label(row) == "forbidden=docs/**~allowed_writes=docs/x.md"


def test_no_forbidden_paths_means_no_conflicts() -> None:
    card = {"objective": "edit docs/x.md", "allowed_writes": ["docs/x.md"]}
    assert task_scope_contract.task_card_path_conflicts(card) == []


def test_required_outputs_inside_forbidden_glob_is_a_conflict() -> None:
    card = {"forbidden": ["docs/**"], "required_outputs": ["docs/x.md"]}
    assert task_scope_contract.task_card_path_conflicts(card) == [
        {"field": "required_outputs", "path": "docs/x.md", "forbidden": "docs/**"}
    ]


def test_objective_prose_is_never_a_conflict_source() -> None:
    card = {"forbidden": ["docs/x.md"], "objective": "Read docs/x.md and summarise it"}
    assert task_scope_contract.task_card_path_conflicts(card) == []


def test_validation_command_naming_forbidden_path_is_a_conflict() -> None:
    card = {"forbidden": ["docs/x.md"], "validation": ["python check.py docs/x.md"]}
    assert task_scope_contract.task_card_path_conflicts(card) == [
        {"field": "validation", "path": "docs/x.md", "forbidden": "docs/x.md"}
    ]
