"""NF-2026-01080: a ``{python}`` validation head is refused at task creation.

Card validation never expands the ``{python}`` placeholder (only quality gates
do), so a card whose validation row starts with it used to be accepted at
creation and then fail launch preflight as ``executable:{python}``.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from aiworkhub import task_scope_contract


def _card(*validation: str) -> dict[str, object]:
    return {"objective": "fix the thing", "validation": list(validation)}


def test_python_placeholder_head_is_refused_with_named_reason_and_hint(tmp_path: Path) -> None:
    refusal = task_scope_contract.creation_scope_refusal(
        tmp_path, _card("{python} -m pytest -q tests/x.py")
    )

    assert refusal is not None
    assert refusal["ok"] is False
    assert refusal["reason"] == "validation_head_placeholder_unresolved"
    assert refusal["stderr"] == "validation_head_placeholder_unresolved:{python}"
    assert refusal["field"] == "validation"
    assert refusal["validation_index"] == 0
    assert refusal["head"] == "{python}"
    assert "`python" in refusal["hint"]
    assert "{python}" in refusal["hint"]


@pytest.mark.parametrize("head", ["{python}", "{py}", "{python3}", "{interpreter}/bin/python"])
def test_any_brace_placeholder_head_is_refused(tmp_path: Path, head: str) -> None:
    refusal = task_scope_contract.creation_scope_refusal(
        tmp_path, _card("python -m pytest -q tests/ok.py", f"{head} -m pytest -q tests/x.py")
    )

    assert refusal is not None
    assert refusal["reason"] == "validation_head_placeholder_unresolved"
    assert refusal["validation_index"] == 1
    assert refusal["head"] == head


def test_concrete_python_head_is_not_refused(tmp_path: Path) -> None:
    card = _card("python -m pytest -q tests/x.py")

    assert task_scope_contract.validation_placeholder_head(card) is None
    assert task_scope_contract.creation_scope_refusal(tmp_path, card) is None
    assert task_scope_contract.creation_scope_reason(tmp_path, card) is None


@pytest.mark.parametrize(
    "row",
    [
        "python -m pytest -q tests/{name}.py",
        "python tools/run.py --python {python}",
        "  python -m pytest -q -k {python}",
    ],
)
def test_placeholder_after_the_head_is_not_refused(tmp_path: Path, row: str) -> None:
    card = _card(row)

    assert task_scope_contract.validation_placeholder_head(card) is None
    assert task_scope_contract.creation_scope_refusal(tmp_path, card) is None


def test_needfix_reason_parity(tmp_path: Path) -> None:
    reason = task_scope_contract.creation_scope_reason(
        tmp_path, _card("{python} -m pytest -q tests/x.py")
    )

    assert reason == "validation_head_placeholder_unresolved:{python}"
