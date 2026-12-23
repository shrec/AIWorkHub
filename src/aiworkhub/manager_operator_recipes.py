"""Leaf vocabulary: the operator recipes the manager contract names (NF-2026-01153).

This module imports nothing from ``aiworkhub`` on purpose. ``core`` builds the
manager bootstrap contract at import time and ``manager_recipe_tools`` imports
``core``; if the contract read these ids from ``manager_recipe_tools`` the two
would form an import cycle. Drift against the catalogue is a test's job
(``tests/test_manager_recipe_contract_nf01153.py``), never an import-time raise.
"""

from __future__ import annotations

RECIPE_RUN_TOOL = "aiworkhub_manager_recipe_run"
# NF-2026-02742: enqueues the whole-suite test-impact map refresh; the hub runs it.
TEST_IMPACT_REFRESH_RECIPE_ID = "aiworkhub.operator.test_impact_refresh"
# NF-2026-03111: read-only answer to "is the pushed commit's CI red, and why".
CI_FAILURES_RECIPE_ID = "aiworkhub.operator.ci_failures"

# The hand-typed command each operator recipe replaces, as (command, recipe_id).
HAND_COMMAND_RECIPES: tuple[tuple[str, str], ...] = (
    ("runtime process-log tail", "aiworkhub.operator.request_log_tail"),
    ("task_queue.sqlite / task_events reads", "aiworkhub.operator.task_events"),
    ("reading candidate worktree files", "aiworkhub.operator.worktree_diff"),
    (
        "reading attempt-artifacts validation.json",
        "aiworkhub.operator.attempt_validation",
    ),
    ("pid / 'is it running' checks", "aiworkhub.operator.process_liveness"),
    ("cost roll-ups", "aiworkhub.operator.usage_rollup"),
    ("ad-hoc pytest", "aiworkhub.operator.repo_test_subset"),
    (
        "whole-suite pytest -p aiworkhub.test_impact_recorder map rebuild",
        TEST_IMPACT_REFRESH_RECIPE_ID,
    ),
)

# Every ``aiworkhub.operator.*`` recipe in CANONICAL_RECIPES, in catalogue order.
OPERATOR_RECIPE_IDS: tuple[str, ...] = (
    "aiworkhub.operator.task_events",
    "aiworkhub.operator.usage_rollup",
    "aiworkhub.operator.request_log_tail",
    "aiworkhub.operator.attempt_validation",
    "aiworkhub.operator.worktree_diff",
    "aiworkhub.operator.posix_replay",
    "aiworkhub.operator.process_liveness",
    "aiworkhub.operator.preflight_card_winnability",
    "aiworkhub.operator.accept_readiness_bundle",
    "aiworkhub.operator.blocked_queue_triage",
    "aiworkhub.operator.request_forensics",
    "aiworkhub.operator.repo_test_subset",
    "aiworkhub.operator.reviewer_eval_replay",
    TEST_IMPACT_REFRESH_RECIPE_ID,
    CI_FAILURES_RECIPE_ID,
)

OPERATOR_RECIPES_CONTRACT: dict[str, object] = {
    "run_tool": RECIPE_RUN_TOOL,
    "instruction": (
        "Before typing a Bash/Python heredoc for one of these jobs, run the "
        "matching recipe; it is bounded, read-only unless noted, and receipted."
    ),
    "hand_command_to_recipe": dict(HAND_COMMAND_RECIPES),
    "recipe_ids": list(OPERATOR_RECIPE_IDS),
}

__all__ = [
    "CI_FAILURES_RECIPE_ID",
    "HAND_COMMAND_RECIPES",
    "OPERATOR_RECIPES_CONTRACT",
    "OPERATOR_RECIPE_IDS",
    "RECIPE_RUN_TOOL",
    "TEST_IMPACT_REFRESH_RECIPE_ID",
]
