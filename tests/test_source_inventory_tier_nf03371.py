"""NF-2026-03371: the ``source_inventory`` contract-tier rule and its anti-drift check.

The rule runs the package-walking guards on every change under ``src/aiworkhub``. The
check below finds every ``tests/test_*.py`` whose Source Graph contract facts say it walks
``src`` (or a path below it), and requires each one to be in the rule or in the named
exemption table, so a new walker cannot land outside the always-run tier unseen.
"""

from __future__ import annotations

from pathlib import Path

from aiworkhub import accept_neighbour_tests as neighbours
from aiworkhub import test_impact_select

REPO_ROOT = Path(__file__).resolve().parents[1]
RULE = "source_inventory"
TARGET = "src/aiworkhub/process_launcher_launch_isolated.py"
# Walkers that are deliberately not in the rule, each with the reason it is safe.
EXEMPT_WALKERS: dict[str, str] = {
    "tests/test_declared_invariants.py": "has its own invariant tier, selected by the invariant lane",
    "tests/test_aiworkhub_standalone_callback_store_b859.py": (
        "copies src/aiworkhub into a temp directory and runs it in isolation; it reads no "
        "package module as data, so no source change needs its run"
    ),
}
WALKER_SOURCE = (
    "from pathlib import Path\n"
    "def test_walks():\n"
    "    root = Path(__file__).resolve().parents[1] / 'src' / 'aiworkhub'\n"
    "    for path in sorted(root.rglob('*.py')):\n"
    "        path.read_text(encoding='utf-8')\n"
)


def _rule_tests() -> tuple[str, ...]:
    return next(rule.tests for rule in neighbours.CONTRACT_TIER_RULES if rule.rule == RULE)


def _package_walkers(repo: Path) -> frozenset[str]:
    """Repo-relative ``tests/test_*.py`` whose contract facts read ``src`` or below."""
    walkers: set[str] = set()
    for path in sorted((repo / "tests").glob("test_*.py")):
        relative = path.relative_to(repo).as_posix()
        facts, _hit = test_impact_select.contract_facts(relative, path.read_bytes())
        if any(prefix == "src" or prefix.startswith("src/") for prefix in facts.scan_prefixes):
            walkers.add(relative)
    return frozenset(walkers)


def _unlisted(walkers: frozenset[str]) -> tuple[str, ...]:
    return tuple(sorted(walkers - set(_rule_tests()) - set(EXEMPT_WALKERS)))


def test_the_source_inventory_rule_is_package_wide_and_never_drifts() -> None:
    rule = next(rule for rule in neighbours.CONTRACT_TIER_RULES if rule.rule == RULE)
    assert rule.trigger == neighbours.TIER_TRIGGER_TREE_INVENTORY
    assert rule.paths == ("src/aiworkhub/*.py",)
    assert rule.drift is False
    assert RULE not in neighbours.contract_tier_drift(["src/aiworkhub/server.py"], repo_root=REPO_ROOT)


def test_a_package_change_selects_every_source_inventory_file_outside_the_budget() -> None:
    selection = neighbours.select_neighbour_tests(REPO_ROOT, [TARGET], [])
    # The invariant lane runs INVARIANT_TESTS on every src change outside the cap, so an
    # invariant in this rule is named there rather than in the selection's ``tests``.
    from aiworkhub.neighbour_select import INVARIANT_TESTS

    present = tuple(
        test
        for test in _rule_tests()
        if test not in INVARIANT_TESTS and (REPO_ROOT / test).is_file()
    )
    assert present, "the source_inventory rule names no test on disk"
    selected = {entry.split("::", 1)[0] for entry in selection.tests}
    deferred = {entry.split("::", 1)[0] for entry in selection.deferred_tests}
    assert set(present) <= selected
    assert not set(present) & deferred
    assert len(selected) > neighbours.DEV_NEIGHBOUR_BUDGET_FILES


def test_every_package_walker_is_in_the_source_inventory_rule_or_exempt() -> None:
    walkers = _package_walkers(REPO_ROOT)
    assert walkers, "the anti-drift scan found no test that walks src"
    unlisted = _unlisted(walkers)
    assert not unlisted, (
        "tests that walk src/aiworkhub are neither in the source_inventory rule nor exempt "
        f"(add them to CONTRACT_TIER_RULES or EXEMPT_WALKERS with a reason): {list(unlisted)}"
    )
    stale = sorted(set(EXEMPT_WALKERS) - walkers)
    assert not stale, f"EXEMPT_WALKERS names tests that no longer walk src: {stale}"


def test_a_new_walker_outside_the_rule_is_reported(tmp_path: Path) -> None:
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "test_planted_walker.py").write_text(WALKER_SOURCE, encoding="utf-8")
    walkers = _package_walkers(tmp_path)
    assert "tests/test_planted_walker.py" in walkers
    assert _unlisted(walkers) == ("tests/test_planted_walker.py",)
