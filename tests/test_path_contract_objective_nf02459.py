from __future__ import annotations

from aiworkhub import task_scope_contract

DENIED = "docs/x.md"


def test_objective_only_mention_of_forbidden_path_is_accepted() -> None:
    card = {
        "objective": f"Fix the parser, but do not edit {DENIED}.",
        "forbidden": [DENIED],
        "allowed_writes": ["src/parser.py"],
        "required_outputs": ["src/parser.py"],
        "validation": ["pytest -q tests/test_parser.py"],
    }
    assert task_scope_contract.task_card_path_conflicts(card) == []
    assert task_scope_contract.path_contract_refusal(card) is None


def test_forbidden_path_in_allowed_writes_is_refused() -> None:
    card = {
        "objective": f"do not edit {DENIED}",
        "forbidden": [DENIED],
        "allowed_writes": [DENIED],
    }
    assert task_scope_contract.task_card_path_conflicts(card) == [
        {"field": "allowed_writes", "path": DENIED, "forbidden": DENIED}
    ]
    refusal = task_scope_contract.path_contract_refusal(card)
    assert refusal is not None
    assert refusal["stderr"] == "contradictory_task_path_contract"


def test_forbidden_path_in_validation_command_is_refused() -> None:
    card = {
        "objective": f"do not edit {DENIED}",
        "forbidden": [DENIED],
        "validation": [f"python check.py {DENIED}"],
    }
    assert task_scope_contract.task_card_path_conflicts(card) == [
        {"field": "validation", "path": DENIED, "forbidden": DENIED}
    ]
