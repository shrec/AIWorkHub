"""RM-2026-00037: risk-signal tests use production-shaped cards only.

(a) The shared factory's card carries ``task_type`` under ``project_context``
exactly as ``core.create_task`` persists it, and nowhere else.
(b) No ``tests/*.py`` passes a hand-written card to ``derive_risk_signals``:
a dict literal, a ``dict()`` call, or a module-level name bound to either as
the card argument fails here, naming ``file:line``.
"""

from __future__ import annotations

import ast
import os
from pathlib import Path

from production_card import (
    create_production_card,
    initialize_card_repository,
    production_cards,  # noqa: F401 - session fixture
)

from aiworkhub import quality_evidence as qe

TESTS_DIR = Path(__file__).resolve().parent
TARGET = "derive_risk_signals"


def _is_hand_written_dict(node: ast.AST) -> bool:
    if isinstance(node, ast.Dict):
        return True
    return (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == "dict"
    )


def _module_dict_names(tree: ast.Module) -> set[str]:
    names: set[str] = set()
    for stmt in tree.body:
        if isinstance(stmt, ast.Assign) and _is_hand_written_dict(stmt.value):
            names.update(t.id for t in stmt.targets if isinstance(t, ast.Name))
        elif (
            isinstance(stmt, ast.AnnAssign)
            and stmt.value is not None
            and _is_hand_written_dict(stmt.value)
            and isinstance(stmt.target, ast.Name)
        ):
            names.add(stmt.target.id)
    return names


def _card_argument(call: ast.Call) -> ast.AST | None:
    if call.args:
        return call.args[0]
    for keyword in call.keywords:
        if keyword.arg == "card":
            return keyword.value
    return None


def _calls_target(call: ast.Call) -> bool:
    func = call.func
    if isinstance(func, ast.Name):
        return func.id == TARGET
    return isinstance(func, ast.Attribute) and func.attr == TARGET


def hand_written_card_violations(source: str, filename: str) -> list[str]:
    """Return ``file:line`` for every hand-written card passed to the target."""

    tree = ast.parse(source, filename=filename)
    dict_names = _module_dict_names(tree)
    violations: list[str] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call) or not _calls_target(node):
            continue
        card = _card_argument(node)
        if card is None:
            continue
        if _is_hand_written_dict(card) or (
            isinstance(card, ast.Name) and card.id in dict_names
        ):
            violations.append(f"{filename}:{node.lineno}")
    return violations


def test_factory_card_carries_task_type_under_project_context(production_cards):  # noqa: F811
    card = production_cards.card()
    assert card["project_context"]["task_type"] == "code"
    assert "task_type" not in card
    research = production_cards.card(task_type="research")
    assert research["project_context"]["task_type"] == "research"
    assert "task_type" not in research
    # The production shape alone drives the code-change signal.
    assert "code_change" in qe.derive_risk_signals(card, ["docs/readme.md"])
    assert "code_change" not in qe.derive_risk_signals(research, ["docs/readme.md"])


def test_factory_builds_each_shape_once_and_hands_out_copies(production_cards):  # noqa: F811
    first = production_cards.card(task_type="research")
    first["validation"].append("mutated")
    second = production_cards.card(task_type="research")
    assert second["task_id"] == first["task_id"]
    assert "mutated" not in second["validation"]


def test_scanner_flags_each_hand_written_card_form():
    source = (
        "from aiworkhub import quality_evidence as qe\n"
        "from aiworkhub.quality_evidence import derive_risk_signals\n"
        "CARD = {'task_type': 'code'}\n"
        "OTHER: dict = dict(task_type='code')\n"
        "qe.derive_risk_signals({'task_type': 'code'}, [])\n"
        "derive_risk_signals(dict(task_type='code'), [])\n"
        "derive_risk_signals(CARD, [])\n"
        "qe.derive_risk_signals(card=OTHER, changed_paths=[])\n"
        "def ok(card):\n"
        "    return qe.derive_risk_signals(card, [])\n"
    )
    assert hand_written_card_violations(source, "tests/sample.py") == [
        "tests/sample.py:5",
        "tests/sample.py:6",
        "tests/sample.py:7",
        "tests/sample.py:8",
    ]


def test_no_test_passes_a_hand_written_card_to_derive_risk_signals():
    files = sorted(TESTS_DIR.glob("*.py"))
    assert files, f"no test files found under {TESTS_DIR}"
    violations: list[str] = []
    for path in files:
        source = path.read_text(encoding="utf-8")
        if TARGET not in source:
            continue
        violations.extend(
            hand_written_card_violations(source, f"tests/{path.name}")
        )
    assert violations == [], (
        "derive_risk_signals must receive a production-shaped card from "
        "tests/production_card.py, not a hand-written dict: "
        + ", ".join(violations)
    )


def test_factory_ignores_an_ambient_canonical_repo_binding(tmp_path, monkeypatch):
    # The MCP server and quality gate export AIWORKHUB_REPO_ROOT; the factory
    # must not trip core.repo_root's repo_root_env_mismatch refusal.
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    monkeypatch.setenv("AIWORKHUB_REPO_ROOT", str(elsewhere))
    root = initialize_card_repository(tmp_path / "repo")
    card = create_production_card(root, "RM37_ENV_0001")
    assert card["project_context"]["task_type"] == "code"
    assert os.environ["AIWORKHUB_REPO_ROOT"] == str(elsewhere)
