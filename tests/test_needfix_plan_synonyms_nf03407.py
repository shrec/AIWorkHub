"""NF-2026-03407: common plan words are coerced before strict validation.

Synonyms only map to vocabulary words; any other unknown field or word is still
refused by validate_task_plan, and a bad plan is refused before the ranking.
"""

from __future__ import annotations

import pytest

from aiworkhub import needfix_store, server
from aiworkhub.needfix_store import NeedFixValidationError


def test_difficulty_and_priority_synonyms_map_to_vocabulary() -> None:
    plan, notes = needfix_store.coerce_task_plan_shape(
        {"difficulty": "medium", "priority": "P2"}
    )
    assert plan == {"difficulty": "standard", "priority": "normal"}
    assert notes == [
        {"field": "priority", "normalization": "P2->normal"},
        {"field": "difficulty", "normalization": "medium->standard"},
    ]
    for word, expected in {"low": "bounded", "easy": "bounded", "small": "bounded",
                           "normal": "standard", "moderate": "standard",
                           "hard": "complex", "large": "complex"}.items():
        assert needfix_store.coerce_task_plan_shape({"difficulty": word})[0] == {
            "difficulty": expected
        }


@pytest.mark.parametrize(
    ("given", "expected"),
    [("P0", "critical"), ("p0", "critical"), ("P1", "high"), ("p1", "high"),
     ("P3", "low"), ("p3", "low")],
)
def test_priority_codes_map_in_both_cases(given: str, expected: str) -> None:
    plan, _ = needfix_store.coerce_task_plan_shape({"priority": given})
    assert plan == {"priority": expected}


def test_exact_vocabulary_words_are_never_changed() -> None:
    plan, notes = needfix_store.coerce_task_plan_shape({"priority": "high", "difficulty": "complex"})
    assert plan == {"priority": "high", "difficulty": "complex"}
    assert notes == []


def test_field_renames_run_before_string_to_list() -> None:
    plan, notes = needfix_store.coerce_task_plan_shape(
        {"validation_commands": ["pytest -q"], "acceptance_criteria": "it works"}
    )
    assert plan == {"validation": ["pytest -q"], "acceptance": ["it works"]}
    assert notes == [
        {"field": "validation_commands", "normalization": "renamed_to:validation"},
        {"field": "acceptance_criteria", "normalization": "renamed_to:acceptance"},
        {"field": "acceptance", "normalization": "str_to_list"},
    ]


def test_rename_is_skipped_when_both_names_are_present_and_validation_refuses() -> None:
    plan, notes = needfix_store.coerce_task_plan_shape(
        {"validation": ["a"], "validation_commands": ["b"]}
    )
    assert plan == {"validation": ["a"], "validation_commands": ["b"]}
    assert notes == []
    with pytest.raises(NeedFixValidationError, match="unsupported fields"):
        needfix_store.validate_task_plan(plan)


def test_unknown_words_and_fields_are_still_refused() -> None:
    plan, notes = needfix_store.coerce_task_plan_shape({"priority": "urgent"})
    assert plan == {"priority": "urgent"} and notes == []
    with pytest.raises(NeedFixValidationError):
        needfix_store.validate_task_plan(plan)
    plan, _ = needfix_store.coerce_task_plan_shape({"checks": ["x"]})
    with pytest.raises(NeedFixValidationError, match="unsupported fields"):
        needfix_store.validate_task_plan(plan)


def test_coercion_is_deterministic_and_leaves_the_input_untouched() -> None:
    source = {"difficulty": "hard", "validation_commands": ["x"], "task_id": "t"}
    first = needfix_store.coerce_task_plan_shape(source)
    assert source == {"difficulty": "hard", "validation_commands": ["x"], "task_id": "t"}
    assert first == needfix_store.coerce_task_plan_shape(dict(source))


def test_bad_plan_is_refused_before_the_workforce_ranking_runs(monkeypatch) -> None:
    def _ranking_must_not_run(*args, **kwargs):
        raise AssertionError("workforce ranking ran for a bad plan")

    monkeypatch.setattr(server, "_needfix_rank_launch_contract", _ranking_must_not_run)
    with pytest.raises(NeedFixValidationError, match="unsupported fields"):
        server._normalize_needfix_task_plan("NF-2026-03407", {"checks": ["x"]})
