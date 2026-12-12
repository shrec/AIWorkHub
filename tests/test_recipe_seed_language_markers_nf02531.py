"""NF-2026-02531: recipe seeding asks whether the repository has the language.

Measured on a hosted C++ project: ``recipe_seed_canonical`` registered
``validation.pytest`` and ``validation.node_test`` because python+pytest and
node resolve on the operator's machine, although the repository has neither
language. The verdict now reads language markers from the project's own file
tree FIRST; host availability is only consulted for a language the repository
actually has.

The toolchain evidence is stated, never sampled from this host, so no test here
depends on which tools the machine running it has installed.
"""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

from aiworkhub import manager_recipe_tools as mrt
from aiworkhub import tool_recipes as tr

PYTEST = "aiworkhub.validation.pytest"
RUFF = "aiworkhub.validation.ruff_check"
NODE = "aiworkhub.validation.node_test"
CTEST = "aiworkhub.validation.ctest"
GATE = "aiworkhub.validation.package_gate_pytest"
LANGUAGE_GATED = {PYTEST, RUFF, NODE, CTEST, GATE}


def _host_with_everything() -> dict[str, object]:
    """A host where every probed tool resolves and no toolchain is declared."""
    return {
        "available": True,
        "declared": (),
        "declares_toolchain": False,
        "modules": frozenset({"pytest", "ruff"}),
        "resolved": frozenset({"python", "node", "ctest"}),
        "missing_modules": frozenset(),
        "missing_executables": frozenset(),
        "absent_paths": frozenset(),
        "error": "",
    }


@pytest.fixture(autouse=True)
def _stated_host(monkeypatch):
    monkeypatch.setattr(mrt, "_project_evidence", lambda _root: _host_with_everything())


def _tree(root: Path, *relative: str) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    for name in relative:
        target = root / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("", encoding="utf-8")
    return root


def _plan(root: Path) -> tuple[set[str], dict[str, list[str]]]:
    plan = mrt.seeding_plan(root)
    selected = {recipe.id for recipe in plan["selected"]}
    withheld = {entry["recipe_id"]: list(entry["reasons"]) for entry in plan["withheld"]}
    return selected, withheld


def test_a_cpp_only_repository_is_seeded_ctest_and_no_python_or_node(tmp_path):
    root = _tree(
        tmp_path / "cpp", "CMakeLists.txt", "CMakePresets.json", "src/main.cpp"
    )

    selected, withheld = _plan(root)

    assert CTEST in selected
    assert not selected & {PYTEST, RUFF, NODE, GATE}
    assert withheld[PYTEST] == ["language_absent:python"]
    assert withheld[RUFF] == ["language_absent:python"]
    assert withheld[GATE] == ["language_absent:python"]
    assert withheld[NODE] == ["language_absent:node"]
    assert {recipe.id for recipe in mrt.UNIVERSAL_RECIPES} <= selected


def test_a_python_repository_is_still_seeded_pytest_and_not_ctest_or_node(tmp_path):
    root = _tree(tmp_path / "py", "pyproject.toml")

    selected, withheld = _plan(root)

    assert {PYTEST, RUFF} <= selected
    assert withheld[NODE] == ["language_absent:node"]
    assert withheld[CTEST] == ["language_absent:cmake"]


@pytest.mark.parametrize(
    "marker",
    [
        "pyproject.toml",
        "setup.py",
        "setup.cfg",
        "requirements.txt",
        "requirements-dev.txt",
        "services/api/pyproject.toml",
    ],
)
def test_every_python_marker_counts_anywhere_in_the_tree(tmp_path, marker):
    selected, _ = _plan(_tree(tmp_path / "py", marker))

    assert PYTEST in selected


def test_a_repository_with_package_json_is_still_seeded_node_test(tmp_path):
    selected, _ = _plan(_tree(tmp_path / "js", "package.json"))

    assert NODE in selected
    assert PYTEST not in selected


def test_a_package_json_in_a_subdirectory_still_means_node(tmp_path):
    selected, _ = _plan(_tree(tmp_path / "ext", "vscode-extension/package.json"))

    assert NODE in selected


def test_ctest_needs_both_cmakelists_and_a_presets_file(tmp_path):
    only_lists, withheld = _plan(_tree(tmp_path / "a", "CMakeLists.txt"))
    only_presets, _ = _plan(_tree(tmp_path / "b", "CMakePresets.json"))
    user_presets, _ = _plan(_tree(tmp_path / "c", "CMakeLists.txt", "CMakeUserPresets.json"))

    assert CTEST not in only_lists
    assert withheld[CTEST] == ["language_absent:cmake"]
    assert CTEST not in only_presets
    assert CTEST in user_presets


def test_the_language_verdict_precedes_every_host_availability_fact(tmp_path):
    """No language means ``language_absent`` even when the host cannot be measured."""
    unmeasurable = _host_with_everything() | {"available": False, "error": "boom"}
    requirement = next(r for r in mrt.CONDITIONAL_REQUIREMENTS if r.recipe_id == NODE)

    seed, reasons = mrt._requirement_verdict(
        _tree(tmp_path / "empty"), requirement, unmeasurable
    )

    assert (seed, reasons) == (False, ["language_absent:node"])


def test_a_declared_toolchain_does_not_seed_a_language_the_repository_lacks(tmp_path):
    declared = _host_with_everything() | {
        "declared": ("python", "node"),
        "declares_toolchain": True,
    }
    requirement = next(r for r in mrt.CONDITIONAL_REQUIREMENTS if r.recipe_id == NODE)

    seed, reasons = mrt._requirement_verdict(
        _tree(tmp_path / "py", "pyproject.toml"), requirement, declared
    )

    assert (seed, reasons) == (False, ["language_absent:node"])


def test_existing_reasons_still_apply_after_the_language_marker_passes(tmp_path):
    declared = _host_with_everything() | {
        "declared": ("python",),
        "declares_toolchain": True,
    }
    requirement = next(r for r in mrt.CONDITIONAL_REQUIREMENTS if r.recipe_id == NODE)

    seed, reasons = mrt._requirement_verdict(
        _tree(tmp_path / "js", "package.json"), requirement, declared
    )

    assert seed is False
    assert reasons == ["toolchain_not_declared:node"]


def test_a_tree_walk_ignores_dependency_directories(tmp_path):
    root = _tree(tmp_path / "vendored", "node_modules/dep/package.json", "src/a.cpp")

    selected, withheld = _plan(root)

    assert NODE not in selected
    assert withheld[NODE] == ["language_absent:node"]


def test_a_git_repository_is_listed_through_git_and_honours_ignore_rules(tmp_path):
    if shutil.which("git") is None:
        pytest.skip("git is not available")
    root = _tree(tmp_path / "repo", "main.cpp", "generated/tool.py", ".gitignore")
    (root / ".gitignore").write_text("generated/\n", encoding="utf-8")
    try:
        initialised = subprocess.run(
            ["git", "init", "-q"],
            cwd=str(root),
            capture_output=True,
            check=False,
            timeout=60,
        )
    except (OSError, subprocess.SubprocessError):
        pytest.skip("git init is not usable here")
    if initialised.returncode != 0:
        pytest.skip("git init is not usable here")

    files = mrt._repository_files(root).files

    assert "main.cpp" in files
    assert "generated/tool.py" not in files
    selected, withheld = _plan(root)
    assert PYTEST not in selected
    assert withheld[PYTEST] == ["language_absent:python"]


def test_a_truncated_listing_names_itself_not_a_missing_language(tmp_path, monkeypatch):
    """Fix 1: a partial listing cannot prove a language absent."""
    monkeypatch.setattr(mrt, "_REPOSITORY_FILE_LIMIT", 2)
    root = _tree(tmp_path / "big", "a.cpp", "b.cpp", "c.cpp", "pyproject.toml")

    listing = mrt._repository_files(root)
    _, withheld = _plan(root)

    assert listing.problem == mrt.LISTING_TRUNCATED
    assert len(listing.files) == 2
    assert withheld[PYTEST] == ["listing_truncated"]
    assert withheld[NODE] == ["listing_truncated"]


def test_an_unreadable_listing_names_itself_not_a_missing_language(tmp_path, monkeypatch):
    """Fix 1: an unlistable tree is ``listing_unavailable``, never ``language_absent``."""
    root = _tree(tmp_path / "gone", "main.cpp")

    def _boom(_root):
        raise OSError("unreadable")

    monkeypatch.setattr(mrt, "_walk_listing", _boom)

    assert mrt._repository_files(root) == mrt._Listing((), mrt.LISTING_UNAVAILABLE)
    _, withheld = _plan(root)
    assert withheld[PYTEST] == ["listing_unavailable"]
    assert withheld[CTEST] == ["listing_unavailable"]


def test_a_marker_found_in_a_partial_listing_still_seeds(tmp_path, monkeypatch):
    monkeypatch.setattr(mrt, "_REPOSITORY_FILE_LIMIT", 2)
    root = _tree(tmp_path / "big", "a.cpp", "package.json", "z.cpp")

    selected, _ = _plan(root)

    assert NODE in selected


def test_a_bare_python_file_is_not_a_python_project(tmp_path):
    """Fix 2: a C++ project's own tools/ library does not make it Python."""
    root = _tree(tmp_path / "cpp", "CMakeLists.txt", "CMakePresets.json", "tools/gen.py")

    selected, withheld = _plan(root)

    assert not selected & {PYTEST, RUFF, GATE}
    assert withheld[PYTEST] == ["language_absent:python"]
    assert "*.py" not in mrt._PYTHON_MARKERS


@pytest.mark.parametrize(
    "directory", ["build", "dist", "out", "target", ".tox", "vendor"]
)
def test_the_fallback_walk_prunes_build_and_vendored_output(tmp_path, directory):
    """Fix 3: output directories never contribute false language markers."""
    root = _tree(
        tmp_path / "cpp",
        "main.cpp",
        f"{directory}/pyproject.toml",
        f"{directory}/pkg/package.json",
    )

    selected, withheld = _plan(root)

    assert not selected & {PYTEST, NODE}
    assert withheld[PYTEST] == ["language_absent:python"]
    assert withheld[NODE] == ["language_absent:node"]


def test_the_ctest_recipe_renders_the_preset_and_is_conditional():
    by_id = {recipe.id: recipe for recipe in mrt.CANONICAL_RECIPES}
    recipe = by_id[CTEST]
    requirement = next(r for r in mrt.CONDITIONAL_REQUIREMENTS if r.recipe_id == CTEST)

    assert recipe.version == "1.0.0"
    assert tr.build_argv(recipe, {"preset": "debug"}) == ("ctest", "--preset", "debug")
    assert [(p.name, p.required) for p in recipe.parameters] == [("preset", True)]
    assert requirement.executables == ("ctest",)
    assert CTEST in mrt.CONDITIONAL_RECIPE_IDS
    assert CTEST not in {r.id for r in mrt.UNIVERSAL_RECIPES}


def test_every_language_gated_requirement_names_its_language_and_markers():
    gated = {r.recipe_id for r in mrt.CONDITIONAL_REQUIREMENTS if r.markers}

    assert gated == LANGUAGE_GATED
    assert all(r.language for r in mrt.CONDITIONAL_REQUIREMENTS if r.markers)
