"""NF-2026-02784: repo-wide guard tests that read files as data are selected at accept.

Measured at the 0.13.38 cut: four accepted cards each broke a repo-wide guard that the
bounded neighbour run never ran. The contract-tier table gained three rules
(``conftest_shape``, ``policy_render``, ``sandbox_grant``), one per guard that reads a
file as data. Each fires on its trigger paths and on no unrelated path.

Why the existing ``tree_inventory`` rule did not select the wall-clock guard for a newly
added test file: the rule *did* select it (``contract_tier`` carried the guard). The
dev budget then deferred it. Contract-tier entries rank at the invariant tier, below
every reach file, and only ``structural_reference`` files were pinned, so a wide reach
filled the 12-file budget and the guard landed in ``deferred_tests``. The fix pins every
``contract_tier`` file after the budget fill, so a guard a rule selected is never cut.
"""

from __future__ import annotations

import subprocess
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from aiworkhub import accept_neighbour_tests as neighbours

REPO_ROOT = Path(__file__).resolve().parents[1]
WALL_CLOCK_GUARD = "tests/test_wall_clock_bounds_nf02548.py"
RANKED = "tests/test_ranked_neighbour.py"
GIT_TIMEOUT_SECONDS = 60
NEW_RULE_NAMES = ("conftest_shape", "policy_render", "sandbox_grant")
# rule -> (trigger paths, selected guard tests)
NEW_RULES: dict[str, tuple[tuple[str, ...], tuple[str, ...]]] = {
    "conftest_shape": (
        ("tests/conftest.py",),
        (
            "tests/test_impact_conftest_fanout_nf02691.py",
            "tests/test_conftest_git_env_scrub_nf02744.py",
        ),
    ),
    "policy_render": (
        (
            "docs/AIWORKHUB_TOOL_USE_POLICY.md",
            "CLAUDE.md",
            "AGENTS.md",
            "scripts/sync_aiworkhub_tool_policy.py",
            "src/aiworkhub/agent_tool_instructions.py",
        ),
        ("tests/test_aiworkhub_tool_policy_alignment.py",),
    ),
    "sandbox_grant": (
        (
            "src/aiworkhub/windows_appcontainer.py",
            "src/aiworkhub/process_launcher_launch_isolated.py",
        ),
        ("tests/test_process_launcher_launch_isolated.py",),
    ),
}
UNRELATED = ("src/aiworkhub/unrelated_module.py", "docs/notes.md", "tests/helpers/data.json")


def _rule(name: str) -> neighbours.ContractTierRule:
    return next(rule for rule in neighbours.CONTRACT_TIER_RULES if rule.rule == name)


def _on_disk(root: Path, *paths: str) -> None:
    for relative in paths:
        target = root / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("", encoding="utf-8")


def _tracked_paths() -> frozenset[str] | None:
    """Tracked paths, or ``None`` when git cannot list this checkout.

    A request-scoped worker worktree is a sparse checkout whose git metadata is not
    reachable (``git ls-files`` exits 128), so there a path missing from disk is not
    evidence that it is missing from the repository.
    """
    try:
        completed = subprocess.run(
            ["git", "-C", str(REPO_ROOT), "ls-files", "-z"],
            capture_output=True,
            timeout=GIT_TIMEOUT_SECONDS,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if completed.returncode != 0 or not completed.stdout:
        return None
    return frozenset(
        item.decode("utf-8") for item in completed.stdout.split(b"\0") if item
    )


@pytest.fixture(autouse=True)
def _ranked_lane(monkeypatch: pytest.MonkeyPatch) -> None:
    def fake_select(
        root: Path, changed: Any, declared: Any, limit: int, candidate_root: Any
    ) -> neighbours.NeighbourSelection:
        return neighbours.NeighbourSelection(
            tests=(RANKED,), reason="", limit=limit, related_count=1
        )

    monkeypatch.setattr(neighbours, "_impact_lane", lambda *_a, **_k: (None, "stubbed"))
    monkeypatch.setattr(neighbours, "_select", fake_select)


def test_added_test_guard_survives_a_wide_reach(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _on_disk(tmp_path, WALL_CLOCK_GUARD)
    reach = tuple(f"tests/test_reach_{index:02d}.py" for index in range(13))

    def fake_reach(
        root: Path, selection: neighbours.NeighbourSelection, *_a: Any, **_k: Any
    ) -> neighbours.NeighbourSelection:
        return replace(selection, reach=reach, tests=selection.tests + reach)

    monkeypatch.setattr(neighbours, "_with_reach", fake_reach)
    selection = neighbours.select_neighbour_tests(
        tmp_path, ["src/aiworkhub/some_module.py", "tests/test_brand_new_probe.py"], []
    )
    assert selection.budget_files == neighbours.DEV_NEIGHBOUR_BUDGET_FILES == 12
    assert WALL_CLOCK_GUARD in selection.contract_tier
    assert WALL_CLOCK_GUARD in selection.tests, selection.deferred_tests
    assert WALL_CLOCK_GUARD not in selection.deferred_tests


def test_added_test_file_selects_the_wall_clock_guard(tmp_path: Path) -> None:
    _on_disk(tmp_path, WALL_CLOCK_GUARD)
    selection = neighbours.select_neighbour_tests(
        tmp_path, ["tests/test_brand_new_probe.py"], []
    )
    assert WALL_CLOCK_GUARD in selection.contract_tier
    assert WALL_CLOCK_GUARD in selection.tests


@pytest.mark.parametrize("name", NEW_RULE_NAMES)
def test_new_rule_fires_on_each_trigger_path(name: str, tmp_path: Path) -> None:
    triggers, guards = NEW_RULES[name]
    rule = _rule(name)
    assert rule.trigger == neighbours.TIER_TRIGGER_CHANGED
    assert rule.paths == triggers
    assert rule.tests == guards
    _on_disk(tmp_path, *guards)
    for trigger in triggers:
        selection = neighbours.select_neighbour_tests(tmp_path, [trigger], [])
        reasons = {row["test"]: row["reason"] for row in selection.contract_tier_reasons}
        for guard in guards:
            assert guard in selection.contract_tier, (name, trigger)
            assert guard in selection.tests, (name, trigger)
            assert reasons[guard] == f"contract_tier:{name}:{trigger}"


@pytest.mark.parametrize("name", NEW_RULE_NAMES)
def test_new_rule_does_not_fire_on_an_unrelated_path(name: str, tmp_path: Path) -> None:
    _, guards = NEW_RULES[name]
    _on_disk(tmp_path, *guards)
    for unrelated in UNRELATED:
        selection = neighbours.select_neighbour_tests(tmp_path, [unrelated], [])
        for guard in guards:
            assert guard not in selection.contract_tier, (name, unrelated)
            assert guard not in selection.tests, (name, unrelated)


@pytest.mark.parametrize("name", NEW_RULE_NAMES)
def test_new_rule_names_only_paths_that_exist_in_the_tree(name: str) -> None:
    triggers, guards = NEW_RULES[name]
    named = (*triggers, *guards)
    assert set(named) == {*_rule(name).paths, *_rule(name).tests}
    absent = [path for path in named if not (REPO_ROOT / path).is_file()]
    if not absent:
        return
    tracked = _tracked_paths()
    if tracked is None:
        pytest.skip(
            "validation_unsupported_in_sandbox: sparse worktree without reachable git "
            f"metadata cannot show whether {absent} exist in the full tree"
        )
    assert not set(absent) - tracked, f"{name}: not tracked: {sorted(set(absent) - tracked)}"
