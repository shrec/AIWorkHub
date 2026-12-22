"""NF-2026-02698: accept selects a tree-scanning guard when a path under its root changes.

b5124fe7 added a test with a raw ``elapsed < 2.0`` bound and was accepted green:
``tests/test_wall_clock_bounds_nf02548.py`` parses every ``tests/*.py`` but has no import
edge to the file it judges, so no lane selected it. The ``tree_inventory`` trigger selects
a guard for any changed path under a root glob, and a repository declares more rules of
that shape in its policy (``accept.contract_tier_rules``), refused whole when malformed.
"""

from __future__ import annotations

import importlib.util
import json
import sys
import time
from copy import deepcopy
from pathlib import Path
from typing import Any

import pytest

from aiworkhub import accept_neighbour_tests as neighbours
from aiworkhub import repo_policy

GUARD = "tests/test_wall_clock_bounds_nf02548.py"
RANKED = "tests/test_ranked_neighbour.py"
RAW_BOUND = """\
import time


def test_raw_bound():
    started = time.perf_counter()
    elapsed = time.perf_counter() - started
    assert elapsed < 2.0
"""
DECLARED_TEST = "tests/test_web_inventory.py"
DECLARED = {"rule": "web_inventory", "roots": ["web/**/*.ts"], "tests": [DECLARED_TEST]}


@pytest.fixture(autouse=True)
def _ranked_lane(monkeypatch: pytest.MonkeyPatch) -> None:
    """The ranked lanes return one fixed neighbour, so only the tiers decide."""

    def fake_select(
        root: Path, changed: Any, declared: Any, limit: int, candidate_root: Any
    ) -> neighbours.NeighbourSelection:
        return neighbours.NeighbourSelection(
            tests=(RANKED,), reason="", limit=limit, related_count=1
        )

    monkeypatch.setattr(neighbours, "_impact_lane", lambda *_a, **_k: (None, "stubbed"))
    monkeypatch.setattr(neighbours, "_select", fake_select)


def _on_disk(root: Path, *paths: str, text: str = "") -> None:
    for relative in paths:
        target = root / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")


def _declare(root: Path, *rules: Any, section: Any = None) -> None:
    policy = deepcopy(repo_policy.DEFAULT_POLICY)
    policy["accept"] = section if section is not None else {"contract_tier_rules": list(rules)}
    target = repo_policy.policy_path(root)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(policy), encoding="utf-8")


def _reasons(selection: neighbours.NeighbourSelection) -> dict[str, str]:
    return {row["test"]: row["reason"] for row in selection.contract_tier_reasons}


@pytest.fixture
def guard(monkeypatch: pytest.MonkeyPatch) -> Any:
    """The wall-clock guard module, loaded by path under a private name."""

    path = Path(__file__).resolve().parent / Path(GUARD).name
    name = "nf02698_wall_clock_guard"
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, name, module)
    spec.loader.exec_module(module)
    return module


# --- the root glob ---------------------------------------------------------------


@pytest.mark.parametrize(
    ("glob", "path", "expected"),
    [
        ("tests/*.py", "tests/test_x.py", True),
        ("tests/*.py", "tests/sub/test_x.py", False),
        ("tests/*.py", "tests_extra/test_x.py", False),
        ("tests/*.py", "src/aiworkhub/test_x.py", False),
        ("tests/*.py", "tests/test_x.pyc", False),
        ("tests/**/*.py", "tests/test_x.py", True),
        ("tests/**/*.py", "tests/a/b/test_x.py", True),
        ("tests/**/*.py", "xtests/test_x.py", False),
        ("web/**", "web/a/b.ts", True),
        ("web/**", "web", False),
        ("**/*.ts", "a/b/c.ts", True),
        ("**/*.ts", "c.ts", True),
        ("a/*/c.py", "a/b/c.py", True),
        ("a/*/c.py", "a/b/d/c.py", False),
        ("a.b/*.py", "aXb/x.py", False),
    ],
)
def test_the_root_glob_is_segment_aware(glob: str, path: str, expected: bool) -> None:
    assert neighbours.glob_matches(glob, path) is expected


# The matcher is a segment walk, not a regex: each row is a documented result.
@pytest.mark.parametrize(
    ("glob", "path", "expected"),
    [
        ("a/b.py", "a/b.py", True),  # plain
        ("a/b.py", "a/c.py", False),
        ("a/*.py", "a/.py", True),  # ``*`` matches the empty run
        ("a/*b*.py", "a/xxbyy.py", True),
        ("a/*b*.py", "a/xxyy.py", False),
        ("a/*", "a/b/c", False),  # ``*`` never crosses ``/``
        ("a/**/c", "a/c", True),  # mid ``**`` matches zero directories
        ("a/**/c", "a/b/c", True),
        ("a/**/c", "a/b/b/c", True),
        ("a/**/c", "a//c", False),  # an empty segment is not a directory
        ("**/**/c", "x/y/c", True),
        ("a/**", "a/b", True),  # trailing ``**`` needs something beneath
        ("a/**", "a", False),
        ("a/**", "a/", False),
        ("**", "a", True),
        ("**", "", False),
        ("a/**/*.ts", "a/b/c/d.js", False),
    ],
)
def test_the_segment_matcher_gives_the_documented_results(
    glob: str, path: str, expected: bool
) -> None:
    assert neighbours.glob_matches(glob, path) is expected


@pytest.mark.wall_clock_bound
def test_a_hostile_glob_is_matched_in_bounded_time() -> None:
    """Valid under the declaration rules, ruinous for a backtracking regex (99 s measured)."""
    from conftest import wall_clock_scale

    glob = "**/*a*a/*a*a/*a*a/*a*a/**/*a*a"
    assert neighbours._valid_root_glob(glob)
    path = "/".join(["a" * 40] * 6) + "/b"
    started = time.perf_counter()
    matched = neighbours.glob_matches(glob, path)
    assert time.perf_counter() - started < 1.0 * wall_clock_scale()
    assert matched is False


# --- the static rule ---------------------------------------------------------------


def test_a_new_test_with_a_raw_wall_clock_bound_selects_the_guard_and_the_guard_fails(
    tmp_path: Path, guard: Any
) -> None:
    root, candidate = tmp_path / "repo", tmp_path / "candidate"
    _on_disk(root, GUARD)
    # NF-2026-02951: a selected test absent from the candidate tree is dropped, so the
    # candidate snapshot carries the guard as a real sealed snapshot would.
    _on_disk(candidate, GUARD)
    _on_disk(candidate, "tests/test_new_raw.py", text=RAW_BOUND)
    selection = neighbours.select_neighbour_tests(
        root, ["tests/test_new_raw.py"], [], candidate_root=candidate
    )
    assert GUARD in selection.tests
    assert _reasons(selection)[GUARD] == "contract_tier:tree_inventory:tests/test_new_raw.py"
    assert selection.evidence()["contract_tier"] == [GUARD]
    # The selected guard really fails on that candidate (its own inventory, not a stub).
    _scanned, hits = guard.scan_tests(candidate / "tests")
    assert guard.unlisted(hits) == ["tests/test_new_raw.py::test_raw_bound"]


def test_the_rule_is_the_static_table_row_for_the_wall_clock_guard() -> None:
    rule = next(rule for rule in neighbours.CONTRACT_TIER_RULES if rule.rule == "tree_inventory")
    assert rule.trigger == neighbours.TIER_TRIGGER_TREE_INVENTORY
    assert rule.tests == (GUARD,)
    assert rule.paths == ("tests/*.py",)


@pytest.mark.parametrize("path", ["tests/test_existing.py", "tests/conftest.py"])
def test_an_edited_or_deleted_file_under_the_root_selects_the_guard(
    tmp_path: Path, path: str
) -> None:
    _on_disk(tmp_path, GUARD, path)
    assert GUARD in neighbours.select_neighbour_tests(tmp_path, [path], []).contract_tier
    selection = neighbours.select_neighbour_tests(tmp_path, ["tests/test_deleted.py"], [])
    assert GUARD in selection.contract_tier


@pytest.mark.parametrize(
    "path",
    [
        "src/aiworkhub/unrelated_module.py",
        "tests/sub/test_deep.py",
        "tests_extra/test_x.py",
        "docs/notes.md",
        "tests",
    ],
)
def test_a_change_outside_the_scanned_root_does_not_select_the_guard(
    tmp_path: Path, path: str
) -> None:
    _on_disk(tmp_path, GUARD)
    selection = neighbours.select_neighbour_tests(tmp_path, [path], [])
    assert selection.contract_tier == ()
    assert GUARD not in selection.tests
    assert "contract_tier" not in selection.evidence()


def test_a_declared_validation_that_names_the_guard_is_not_run_twice(tmp_path: Path) -> None:
    _on_disk(tmp_path, GUARD)
    declared = [f"python -m pytest -q {GUARD}"]
    selection = neighbours.select_neighbour_tests(tmp_path, ["tests/test_x.py"], declared)
    assert selection.contract_tier == ()


def test_a_static_guard_absent_from_the_repository_is_not_applicable(tmp_path: Path) -> None:
    # A hosted repository does not carry AIWorkHub's guard: nothing runs, nothing is named.
    selection = neighbours.select_neighbour_tests(tmp_path, ["tests/test_x.py"], [])
    assert selection.contract_tier == ()
    assert GUARD not in {row["test"] for row in selection.contract_tier_skipped}


# --- declared rules ---------------------------------------------------------------


def test_a_declared_rule_selects_its_tests_for_a_matching_change_only(tmp_path: Path) -> None:
    _on_disk(tmp_path, DECLARED_TEST, GUARD)
    _declare(tmp_path, DECLARED)
    selection = neighbours.select_neighbour_tests(tmp_path, ["web/app/view.ts"], [])
    assert selection.contract_tier == (DECLARED_TEST,)
    assert _reasons(selection) == {DECLARED_TEST: "contract_tier:web_inventory:web/app/view.ts"}
    assert selection.contract_tier_reason == ""
    other = neighbours.select_neighbour_tests(tmp_path, ["web/app/view.css", "api/view.ts"], [])
    assert DECLARED_TEST not in other.tests
    assert other.contract_tier == ()


def test_declared_rules_follow_the_static_table_in_declared_order(tmp_path: Path) -> None:
    _on_disk(tmp_path, DECLARED_TEST, GUARD, "tests/test_second.py")
    second = {"rule": "second", "roots": ["tests/*.py"], "tests": ["tests/test_second.py"]}
    _declare(tmp_path, DECLARED, second)
    selection = neighbours.select_neighbour_tests(
        tmp_path, ["web/view.ts", "tests/test_a.py"], []
    )
    assert selection.contract_tier == (GUARD, DECLARED_TEST, "tests/test_second.py")


def test_a_declared_rule_test_missing_on_disk_is_skipped_and_named(tmp_path: Path) -> None:
    _declare(tmp_path, DECLARED)
    selection = neighbours.select_neighbour_tests(tmp_path, ["web/view.ts"], [])
    assert selection.contract_tier == ()
    assert {row["test"]: row["reason"] for row in selection.contract_tier_skipped} == {
        DECLARED_TEST: "contract_tier_missing:web_inventory"
    }


def test_the_policy_is_read_from_the_canonical_root_never_the_candidate(tmp_path: Path) -> None:
    root, candidate = tmp_path / "repo", tmp_path / "candidate"
    _on_disk(root, DECLARED_TEST)
    _on_disk(candidate, DECLARED_TEST)
    _declare(candidate, DECLARED)
    selection = neighbours.select_neighbour_tests(
        root, ["web/view.ts"], [], candidate_root=candidate
    )
    assert selection.contract_tier == ()


def test_a_policy_without_the_section_is_unchanged_and_validates_as_before() -> None:
    validated = repo_policy.validate_policy(deepcopy(repo_policy.DEFAULT_POLICY))
    assert "accept" not in validated
    declared = deepcopy(repo_policy.DEFAULT_POLICY)
    declared["accept"] = {"contract_tier_rules": [DECLARED]}
    assert repo_policy.validate_policy(declared)["accept"] == {"contract_tier_rules": [DECLARED]}


def test_a_declared_rule_joins_the_drift_predicate_with_the_repo_root(tmp_path: Path) -> None:
    _declare(tmp_path, DECLARED)
    assert "web_inventory" not in neighbours.contract_tier_drift(["web/view.ts"])
    hits = neighbours.contract_tier_drift(["web/view.ts", "docs/a.md"], repo_root=tmp_path)
    assert hits["web_inventory"] == ("web/view.ts",)
    assert "tree_inventory" not in hits


# --- malformed declarations are refused, never skipped ------------------------------


def _rule(**changes: Any) -> dict[str, Any]:
    row = deepcopy(DECLARED)
    row.update(changes)
    return row


MALFORMED = [
    pytest.param(
        _rule(commands=["pytest"]), "contract_tier_rule_unknown_key:commands", id="commands"
    ),
    pytest.param(_rule(extra=1), "contract_tier_rule_unknown_key:extra", id="unknown-key"),
    pytest.param(_rule(rule="tree_inventory"), "name_reserved:tree_inventory", id="reserved"),
    pytest.param(_rule(rule="Bad Name"), "contract_tier_rule_name_invalid", id="name"),
    pytest.param(_rule(rule=None), "contract_tier_rule_name_invalid", id="no-name"),
    pytest.param(_rule(roots=[]), "contract_tier_rule_roots_invalid:web_inventory", id="no-roots"),
    pytest.param(_rule(roots="web/*.ts"), "contract_tier_rule_roots_invalid", id="roots-str"),
    pytest.param(_rule(roots=["/abs/*.py"]), "root_glob_invalid:web_inventory", id="absolute"),
    pytest.param(_rule(roots=["../up/*.py"]), "root_glob_invalid:web_inventory", id="dotdot"),
    pytest.param(_rule(roots=["a\\b/*.py"]), "root_glob_invalid:web_inventory", id="backslash"),
    pytest.param(_rule(roots=["a/**b/*.py"]), "root_glob_invalid:web_inventory", id="partial-**"),
    pytest.param(_rule(roots=["a//b.py"]), "root_glob_invalid:web_inventory", id="empty-segment"),
    pytest.param(_rule(roots=[""]), "root_glob_invalid:web_inventory", id="empty-glob"),
    pytest.param(_rule(roots=["c:/x/*.py"]), "root_glob_invalid:web_inventory", id="drive"),
    pytest.param(_rule(roots=["a/[ab].py"]), "root_glob_invalid:web_inventory", id="class"),
    pytest.param(_rule(roots=[f"a{i}/*.py" for i in range(9)]), "roots_invalid", id="many-roots"),
    pytest.param(_rule(tests=[]), "contract_tier_rule_tests_invalid:web_inventory", id="no-tests"),
    pytest.param(_rule(tests=["tests/data.json"]), "test_invalid:web_inventory", id="not-python"),
    pytest.param(_rule(tests=["tests/helper.py"]), "test_invalid:web_inventory", id="uncollected"),
    pytest.param(_rule(tests=["../tests/test_x.py"]), "test_invalid:web_inventory", id="up"),
    pytest.param(
        _rule(tests=["tests/test_x.py::test_a"]), "test_invalid:web_inventory", id="node-id"
    ),
    pytest.param(_rule(tests=[3]), "test_invalid:web_inventory", id="test-int"),
    pytest.param(_rule(tests=["tests/test_x.py"] * 17), "tests_invalid", id="many-tests-dupes"),
]


@pytest.mark.parametrize(("row", "cause"), MALFORMED)
def test_a_malformed_declared_rule_is_refused_with_a_named_cause(
    tmp_path: Path, row: dict[str, Any], cause: str
) -> None:
    policy = deepcopy(repo_policy.DEFAULT_POLICY)
    policy["accept"] = {"contract_tier_rules": [row]}
    with pytest.raises(repo_policy.RepoPolicyError, match=cause):
        repo_policy.validate_policy(policy)
    _declare(tmp_path, row)
    with pytest.raises(repo_policy.RepoPolicyError, match=cause):
        repo_policy.load_policy(tmp_path)
    with pytest.raises(repo_policy.RepoPolicyError, match=cause):
        neighbours.declared_tier_rules(tmp_path)
    with pytest.raises(repo_policy.RepoPolicyError, match=cause):
        neighbours.contract_tier_drift(["web/view.ts"], repo_root=tmp_path)


@pytest.mark.parametrize(
    ("section", "cause"),
    [
        pytest.param([DECLARED], "accept_section_invalid", id="section-list"),
        pytest.param({"contract_tier_rules": DECLARED}, "must_be_list", id="rules-object"),
        pytest.param({"contract_tier_rules": [DECLARED] * 2}, "name_duplicate", id="duplicate"),
        pytest.param({"contract_tier_rules": ["web"]}, "must_be_object", id="row-str"),
        pytest.param({"contract_tier_rule": [DECLARED]}, "accept_section_unknown_key", id="typo"),
        pytest.param(
            {"contract_tier_rules": [_rule(rule=f"r{i}") for i in range(17)]},
            "contract_tier_rules_too_many",
            id="too-many",
        ),
    ],
)
def test_a_malformed_accept_section_is_refused_with_a_named_cause(
    section: Any, cause: str
) -> None:
    policy = deepcopy(repo_policy.DEFAULT_POLICY)
    policy["accept"] = section
    with pytest.raises(repo_policy.RepoPolicyError, match=cause):
        repo_policy.validate_policy(policy)


def test_a_malformed_policy_at_accept_is_named_and_never_narrows_the_static_rules(
    tmp_path: Path,
) -> None:
    _on_disk(tmp_path, GUARD, DECLARED_TEST)
    _declare(tmp_path, _rule(commands=["pytest"]))
    selection = neighbours.select_neighbour_tests(tmp_path, ["tests/test_new.py"], [])
    assert selection.contract_tier == (GUARD,)
    assert selection.contract_tier_reason.startswith("contract_tier_policy_invalid:")
    assert "unknown_key:commands" in selection.contract_tier_reason
    assert selection.evidence()["contract_tier_reason"] == selection.contract_tier_reason
    quiet = neighbours.select_neighbour_tests(tmp_path, ["docs/notes.md"], [])
    assert quiet.contract_tier == ()
    assert quiet.contract_tier_reason.startswith("contract_tier_policy_invalid:")
