from __future__ import annotations

import pytest
from production_card import production_cards  # noqa: F401 - session fixture

from aiworkhub import quality_evidence as qe

_PRODUCTION_SURFACE_SIGNALS = {
    "schema_migration",
    "security_sensitive",
    "authority_boundary",
    "concurrency",
}


@pytest.fixture(scope="module")
def card(production_cards):  # noqa: F811
    # A validated code card, as create_task stores it.
    return production_cards.card()


def _signals(card: dict, paths: list[str]) -> set[str]:
    return set(qe.derive_risk_signals(card, paths))


def test_tests_only_diff_derives_no_production_surface_signal(card) -> None:
    signals = _signals(
        card,
        [
            "tests/test_worktree_storage.py",
            "tests/test_sandbox_policy_x.py",
            "tests/test_callback_queue_y.py",
        ],
    )

    assert not signals & _PRODUCTION_SURFACE_SIGNALS
    assert "combined_change" in signals


@pytest.mark.parametrize(
    "path",
    [
        "tests/test_worktree_storage.py",
        "tests\\test_sandbox_policy_x.py",
        "tests/sub/helper_callback.py",
        "pkg/test_token_route.py",
        "pkg/token_route_test.py",
    ],
)
def test_test_paths_alone_do_not_match_production_markers(card, path: str) -> None:
    assert not _signals(card, [path]) & _PRODUCTION_SURFACE_SIGNALS


def test_test_path_keeps_code_change_and_missing_validation_rules(card) -> None:
    # create_task refuses a code card with a write scope and no validation, so
    # the unvalidated card is the stored code card with its validation cleared.
    unvalidated = {**card, "validation": []}
    signals = set(qe.derive_risk_signals(unvalidated, ["tests/test_worktree_storage.py"]))

    assert {"code_change", "missing_validation"} <= signals
    assert "combined_change" not in signals


@pytest.mark.parametrize(
    ("path", "signal"),
    [
        ("src/aiworkhub/task_store.py", "schema_migration"),
        ("src/aiworkhub/storage.py", "schema_migration"),
        ("src/aiworkhub/sandbox_runner.py", "security_sensitive"),
        ("src/aiworkhub/sandbox_runner.py", "authority_boundary"),
        ("src/aiworkhub/callback_queue.py", "concurrency"),
    ],
)
def test_production_path_still_derives_its_signal(card, path: str, signal: str) -> None:
    assert signal in _signals(card, [path])


@pytest.mark.parametrize(
    ("path", "signal"),
    [
        ("src/aiworkhub/task_store.py", "schema_migration"),
        ("src/aiworkhub/sandbox_runner.py", "authority_boundary"),
        ("src/aiworkhub/callback_queue.py", "concurrency"),
    ],
)
def test_mixed_diff_still_derives_production_signal(card, path: str, signal: str) -> None:
    signals = _signals(card, [path, "tests/test_unrelated_thing.py"])

    assert signal in signals
    assert "combined_change" in signals
