"""NF-2026-01153: the manager contract names the operator recipes, and the
recipe listing/usage surfaces say who consumes each recipe.

Before this, the manager-only bootstrap prose never mentioned
``aiworkhub_manager_recipe_run`` or any ``aiworkhub.operator.*`` id, and
``recipe_usage`` folded the 15 hub-internal recipes (finalization / validation /
workspace, performed by the hub itself) into the same "unused" count as the
operator recipes a manager is meant to run, so they read as dead code.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

import aiworkhub.core as core
from aiworkhub import manager_recipe_tools as mrt

_HUB_INTERNAL_PREFIXES = (
    "aiworkhub.finalization.",
    "aiworkhub.validation.",
    "aiworkhub.workspace.",
)


@pytest.fixture
def manager(tmp_path, monkeypatch):
    route = {
        "role": "manager",
        "provider": "claude",
        "repo": str(tmp_path),
        "manager_route": {"thread_id": "sess-nf01153", "provider": "claude"},
    }
    monkeypatch.setattr(core, "manager_bootstrap", lambda: route)
    monkeypatch.setattr(core, "writes_allowed", lambda: True)
    monkeypatch.setattr(core, "repo_root", lambda: tmp_path)
    return tmp_path


def _catalogue_operator_ids() -> list[str]:
    return [
        recipe.id
        for recipe in mrt.CANONICAL_RECIPES
        if recipe.id.startswith("aiworkhub.operator.")
    ]


def test_delivered_bootstrap_contract_names_the_run_tool_and_every_operator_recipe(
    monkeypatch,
):
    monkeypatch.setattr(
        core,
        "_codex_manager_identity",
        lambda: {
            "provider": "codex",
            "session_id": "b8a3d1c4-0000-4000-8000-00000000c0de",
            "thread_id": "b8a3d1c4-0000-4000-8000-00000000c0de",
        },
    )
    monkeypatch.setattr(core, "_claude_manager_identity", lambda: None)
    monkeypatch.setattr(core, "_CONTRACT_DELIVERIES", {})
    monkeypatch.setattr(core, "_run_off_request_path", lambda target, *, name: None)

    reply = core.manager_bootstrap(bootstrap_call=True)

    assert reply["contract_delivered"] is True
    prose = json.dumps(reply["operating_contract"], sort_keys=True)
    assert "aiworkhub_manager_recipe_run" in prose
    operator_ids = _catalogue_operator_ids()
    assert operator_ids, "the catalogue must carry operator recipes"
    for recipe_id in operator_ids:
        assert recipe_id in prose, recipe_id

    block = reply["operating_contract"]["operator_recipes"]
    assert block["run_tool"] == "aiworkhub_manager_recipe_run"
    assert sorted(block["recipe_ids"]) == sorted(operator_ids)
    # Every hand command maps to a recipe that really is in the catalogue.
    assert {
        "aiworkhub.operator.request_log_tail",
        "aiworkhub.operator.task_events",
        "aiworkhub.operator.worktree_diff",
        "aiworkhub.operator.attempt_validation",
        "aiworkhub.operator.process_liveness",
        "aiworkhub.operator.usage_rollup",
        "aiworkhub.operator.repo_test_subset",
        "aiworkhub.operator.test_impact_refresh",
    } == set(block["hand_command_to_recipe"].values())
    assert set(block["hand_command_to_recipe"].values()) <= set(operator_ids)


def test_test_impact_refresh_recipe_is_in_the_catalogue_nf02742():
    """NF-2026-02742: the whole-suite map rebuild is a persisted operator recipe."""
    recipe_id = "aiworkhub.operator.test_impact_refresh"
    assert recipe_id in _catalogue_operator_ids()
    (recipe,) = [item for item in mrt.CANONICAL_RECIPES if item.id == recipe_id]
    assert [getattr(token, "text", None) for token in recipe.argv[:3]] == [
        "python",
        "-m",
        "aiworkhub.test_impact_refresh",
    ]
    assert (recipe_id, "aiworkhub.test_impact_refresh") in mrt.OPERATOR_PACKAGE_MODULES
    assert mrt.recipe_consumer(recipe_id) == "manager"


def test_recipe_consumer_classification():
    assert mrt.recipe_consumer("aiworkhub.operator.task_events") == "manager"
    for prefix in _HUB_INTERNAL_PREFIXES:
        assert mrt.recipe_consumer(prefix + "anything") == "hub_internal"
    assert mrt.recipe_consumer("example.project") == "project"
    assert mrt.recipe_consumer("") == "project"


def test_list_and_usage_rows_carry_the_consumer(manager):
    assert mrt.seed_canonical()["ok"] is True

    listed = {row["recipe_id"]: row for row in mrt.list_registered()["recipes"]}
    usage = {row["recipe_id"]: row for row in mrt.usage()["recipes"]}

    for rows in (listed, usage):
        assert rows["aiworkhub.validation.git_diff_check"]["consumer"] == "hub_internal"
        assert rows["aiworkhub.operator.task_events"]["consumer"] == "manager"
        for recipe_id, row in rows.items():
            assert row["consumer"] == mrt.recipe_consumer(recipe_id)


def test_unused_counts_split_manager_from_hub_internal(manager):
    project_manifest = {
        "id": "example.project_tool",
        "version": "1.0.0",
        "purpose": "A project recipe that is neither operator nor hub-internal.",
        "task_kind": "lint",
        "parameters": [],
        "outputs": [{"name": "report", "type": "stdout", "description": ""}],
        "platforms": [],
        "capabilities": [],
        "risk_class": "none",
        "resource_bounds": {},
        "cache_policy": "never",
        "argv": [["literal", "git"], ["literal", "status"]],
    }
    assert mrt.register(manifest=project_manifest)["ok"] is True
    assert mrt.seed_canonical()["ok"] is True

    report = mrt.usage()
    rows = report["recipes"]
    internal = [r for r in rows if r["recipe_id"].startswith(_HUB_INTERNAL_PREFIXES)]
    operator = [r for r in rows if r["recipe_id"].startswith("aiworkhub.operator.")]
    project = [r for r in rows if r["consumer"] == "project"]

    assert internal and operator
    assert [r["recipe_id"] for r in project] == ["example.project_tool"]
    assert report["unused_hub_internal_count"] == len(internal)
    assert report["unused_manager_count"] == len(operator)
    # Existing keys keep their meaning: unused_count still covers everything.
    assert report["unused_count"] == report["registered_count"] == len(rows)
    assert report["unused_count"] == (
        report["unused_hub_internal_count"]
        + report["unused_manager_count"]
        + len(project)
    )


def test_leaf_operator_ids_match_the_catalogue_without_drift():
    from aiworkhub import manager_operator_recipes as leaf

    catalogue = [
        recipe.id
        for recipe in mrt.CANONICAL_RECIPES
        if mrt.recipe_consumer(recipe.id) == mrt.RECIPE_CONSUMER_MANAGER
    ]
    assert list(leaf.OPERATOR_RECIPE_IDS) == catalogue
    for _command, recipe_id in leaf.HAND_COMMAND_RECIPES:
        assert recipe_id in leaf.OPERATOR_RECIPE_IDS, recipe_id
    # manager_recipe_tools re-exports the same objects: one source of truth.
    assert mrt.OPERATOR_RECIPE_IDS is leaf.OPERATOR_RECIPE_IDS
    assert mrt.HAND_COMMAND_RECIPES is leaf.HAND_COMMAND_RECIPES
    assert core.MANAGER_CONTRACT["operating_contract"]["operator_recipes"] is (
        leaf.OPERATOR_RECIPES_CONTRACT
    )


@pytest.mark.parametrize(
    "module", ["aiworkhub.manager_recipe_tools", "aiworkhub.core"]
)
def test_fresh_interpreter_imports_each_module_first_without_a_cycle(module):
    src_dir = str(Path(core.__file__).resolve().parent.parent)
    env = dict(os.environ)
    env["PYTHONPATH"] = os.pathsep.join(
        part for part in (src_dir, env.get("PYTHONPATH", "")) if part
    )
    completed = subprocess.run(
        [sys.executable, "-c", f"import {module}"],
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert completed.returncode == 0, completed.stderr[-2000:]
