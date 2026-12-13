"""NF-2026-01016: per-project recipe registry, slice 1.

recipe_list rows carry ``origin`` (builtin/project); a manager can retire a
project recipe version with ``aiworkhub_manager_recipe_unregister`` (reached
through the ``aiworkhub_manager_call`` router, never listed). Retirement keeps
the stored row (versions stay immutable) and every run receipt.
"""

from __future__ import annotations

import inspect
import sqlite3
from pathlib import Path

import pytest

import aiworkhub.core as core
from aiworkhub import manager_recipe_tools as mrt
from aiworkhub import mcp_tool_metadata
from aiworkhub import tool_recipes as tr
from aiworkhub import tool_recipes_store as store

_UNREGISTER = "aiworkhub_manager_recipe_unregister"
_PROBE_SOURCE = 'import sys\nsys.stdout.write("ok\\n")\n'


def _route(monkeypatch, root: Path) -> None:
    """Point the verified manager route at ``root`` (the only source of the repo)."""
    route = {
        "role": "manager",
        "provider": "claude",
        "repo": str(root),
        "manager_route": {"thread_id": "sess-nf01016", "provider": "claude"},
    }
    monkeypatch.setattr(core, "manager_bootstrap", lambda: route)
    monkeypatch.setattr(core, "repo_root", lambda: root)


# Not ``project.*``: that namespace belongs to the project tools/ library, whose
# runner re-verifies a tool file; a manager-registered manifest uses its own id.
def _probe(recipe_id: str = "example.nf01016", version: str = "1.0.0", capabilities=()) -> tr.Recipe:
    return tr.Recipe(
        id=recipe_id,
        version=version,
        purpose="A project recipe used only by the NF-2026-01016 tests.",
        task_kind=tr.TaskKind.SCAN,
        parameters=(
            tr.ParamSpec(name="mode", type=tr.ParamType.ENUM, required=True, values=("ok",)),
        ),
        outputs=(tr.OutputSpec(name="report", type=tr.OutputType.STDOUT),),
        capabilities=tuple(capabilities),
        argv=(tr.lit("python"), tr.lit("probe.py"), tr.slot("mode")),
    )


def _manifest(recipe: tr.Recipe) -> dict:
    return dict(tr.recipe_payload(recipe))


@pytest.fixture
def repo(tmp_path, monkeypatch) -> Path:
    root = tmp_path / "repo_a"
    root.mkdir()
    (root / "probe.py").write_text(_PROBE_SOURCE, encoding="utf-8")
    _route(monkeypatch, root)
    monkeypatch.setattr(core, "writes_allowed", lambda: True)
    return root


def _listed(root: Path | None = None) -> dict:
    rows = mrt.list_registered()
    assert rows["ok"] is True, rows
    return {(row["recipe_id"], row["version"]): row for row in rows["recipes"]}


def test_round_trip_register_list_run_unregister_keeps_receipts(repo):
    recipe = _probe()
    registered = mrt.register(manifest=_manifest(recipe))
    assert registered["ok"] is True, registered
    assert registered["requires_grant"] == [] and registered["origin"] == mrt.RECIPE_ORIGIN_PROJECT

    rows = _listed()
    assert rows[(recipe.id, recipe.version)]["origin"] == mrt.RECIPE_ORIGIN_PROJECT

    ran = mrt.run(recipe_id=recipe.id, version=recipe.version, params={"mode": "ok"})
    assert ran["ok"] is True, ran
    receipts_before = store.list_receipts(repo)
    usage_before = store.usage_by_recipe(repo)
    totals_before = mrt.usage()
    assert len(receipts_before) == 1

    retired = mrt.unregister(recipe_id=recipe.id, version=recipe.version)
    assert retired["ok"] is True, retired
    assert retired["recipe_id"] == recipe.id and retired["version"] == recipe.version
    assert retired["digest"] == recipe.digest

    assert (recipe.id, recipe.version) not in _listed()
    gone = mrt.run(recipe_id=recipe.id, version=recipe.version, params={"mode": "ok"})
    assert gone["ok"] is False and gone["reason_code"] == tr.REASON_UNKNOWN_RECIPE
    assert mrt.show(recipe_id=recipe.id)["ok"] is False
    assert store.get_recipe(repo, recipe.id, recipe.version) is None
    assert store.list_recipes(repo) == []
    with pytest.raises(tr.RecipeError):
        store.load_registry(repo).get(recipe.id, recipe.version)

    # Receipts are never touched: the raw evidence is byte-identical.
    assert store.list_receipts(repo) == receipts_before
    assert store.usage_by_recipe(repo) == usage_before
    totals_after = mrt.usage()
    assert totals_after["run_count"] == totals_before["run_count"] == 1
    assert [(row["recipe_id"], row["version"]) for row in totals_after["unregistered_usage"]] == [
        (recipe.id, recipe.version)
    ]
    # The stored row stays (audit read), so the identity is never reusable.
    assert store.stored_digest(repo, recipe.id, recipe.version) == recipe.digest


def test_reregistering_a_retired_version_is_a_duplicate_and_update_is_a_new_version(repo):
    old = _probe(version="1.0.0")
    assert mrt.register(manifest=_manifest(old))["ok"] is True
    assert mrt.unregister(recipe_id=old.id, version=old.version)["ok"] is True

    again = mrt.register(manifest=_manifest(old))
    assert again["ok"] is False and again["reason_code"] == tr.REASON_DUPLICATE
    with pytest.raises(store.ToolRecipeStoreConflictError):
        store.put_recipe(repo, old)

    new = _probe(version="1.1.0")
    assert mrt.register(manifest=_manifest(new))["ok"] is True
    assert set(_listed()) == {(new.id, new.version)}


def test_origin_is_builtin_only_for_an_exact_catalogue_entry(repo):
    builtin = mrt.CANONICAL_RECIPES[0]
    store.put_recipe(repo, builtin)
    project = _probe()
    assert mrt.register(manifest=_manifest(project))["ok"] is True

    rows = _listed()
    assert rows[(builtin.id, builtin.version)]["origin"] == mrt.RECIPE_ORIGIN_BUILTIN
    assert rows[(project.id, project.version)]["origin"] == mrt.RECIPE_ORIGIN_PROJECT
    assert mrt.recipe_origin(builtin) == "builtin" and mrt.recipe_origin(project) == "project"
    assert mrt.show(recipe_id=builtin.id, version=builtin.version)["origin"] == "builtin"


def test_unregister_refuses_builtin_unknown_and_closed_gate_without_store_change(repo, monkeypatch):
    builtin = mrt.CANONICAL_RECIPES[0]
    store.put_recipe(repo, builtin)
    project = _probe()
    assert mrt.register(manifest=_manifest(project))["ok"] is True
    before = _listed()

    refused = mrt.unregister(recipe_id=builtin.id, version=builtin.version)
    assert refused["ok"] is False and refused["reason_code"] == mrt.REASON_BUILTIN_RECIPE
    assert refused["reason_code"] == "builtin_recipe"

    for recipe_id, version in ((project.id, "9.9.9"), ("no.such", "1.0.0"), (project.id, ""), ("", "1.0.0")):
        unknown = mrt.unregister(recipe_id=recipe_id, version=version)
        assert unknown["ok"] is False and unknown["reason_code"] == tr.REASON_UNKNOWN_RECIPE, unknown

    monkeypatch.setattr(core, "writes_allowed", lambda: False)
    gated = mrt.unregister(recipe_id=project.id, version=project.version)
    assert gated["ok"] is False and gated["error"] == "write_gate_closed"
    assert gated["reason_code"] == "write_gate_closed"
    assert _listed() == before

    monkeypatch.setattr(core, "writes_allowed", lambda: True)
    assert mrt.unregister(recipe_id=project.id, version=project.version)["ok"] is True
    twice = mrt.unregister(recipe_id=project.id, version=project.version)
    assert twice["ok"] is False and twice["reason_code"] == tr.REASON_UNKNOWN_RECIPE


def test_unregister_requires_a_verified_manager_route(tmp_path, monkeypatch):
    monkeypatch.setattr(core, "manager_bootstrap", lambda: {"role": "worker"})
    monkeypatch.setattr(core, "writes_allowed", lambda: True)
    monkeypatch.setattr(core, "repo_root", lambda: tmp_path)
    result = mrt.unregister(recipe_id="project.probe", version="1.0.0")
    assert result["ok"] is False and result["error"] == "verified_manager_identity_required"
    assert not store._db_path(tmp_path).exists()


def test_unregister_in_an_empty_repository_creates_no_database(repo):
    result = mrt.unregister(recipe_id="project.probe", version="1.0.0")
    assert result["ok"] is False and result["reason_code"] == tr.REASON_UNKNOWN_RECIPE
    assert not store._db_path(repo).exists()
    with pytest.raises(store.ToolRecipeStoreNotFoundError):
        store.retire_recipe(repo, "project.probe", "1.0.0", "manager:claude:sess")
    assert not store._db_path(repo).exists()


def test_invalid_manifest_is_refused_with_its_reason(repo):
    bad = _manifest(_probe())
    bad["argv"] = [["slot", "mode"]]
    refused = mrt.register(manifest=bad)
    assert refused["ok"] is False and isinstance(refused["reason_code"], str) and refused["reason_code"]
    assert _listed() == {}


def test_privileged_manifest_needs_the_write_gate_and_names_its_grants(repo, monkeypatch):
    privileged = _probe(
        recipe_id="project.fetch", capabilities=(tr.CAPABILITY_NETWORK, tr.CAPABILITY_WRITE)
    )
    monkeypatch.setattr(core, "writes_allowed", lambda: False)
    gated = mrt.register(manifest=_manifest(privileged))
    assert gated["ok"] is False and gated["error"] == "write_gate_closed"
    assert not store._db_path(repo).exists()

    monkeypatch.setattr(core, "writes_allowed", lambda: True)
    registered = mrt.register(manifest=_manifest(privileged))
    assert registered["ok"] is True, registered
    assert registered["requires_grant"] == sorted([tr.CAPABILITY_NETWORK, tr.CAPABILITY_WRITE])
    assert registered["requires_grant"] == mrt.required_grants(privileged)


def test_two_repositories_keep_separate_registries(tmp_path, monkeypatch):
    repo_a, repo_b = tmp_path / "a", tmp_path / "b"
    for root in (repo_a, repo_b):
        root.mkdir()
        (root / "probe.py").write_text(_PROBE_SOURCE, encoding="utf-8")
    monkeypatch.setattr(core, "writes_allowed", lambda: True)
    recipe = _probe()

    _route(monkeypatch, repo_a)
    assert mrt.register(manifest=_manifest(recipe))["ok"] is True
    assert (recipe.id, recipe.version) in _listed()

    _route(monkeypatch, repo_b)
    assert _listed() == {}
    absent = mrt.run(recipe_id=recipe.id, version=recipe.version, params={"mode": "ok"})
    assert absent["ok"] is False and absent["reason_code"] == tr.REASON_UNKNOWN_RECIPE
    refused = mrt.unregister(recipe_id=recipe.id, version=recipe.version)
    assert refused["ok"] is False and refused["reason_code"] == tr.REASON_UNKNOWN_RECIPE

    _route(monkeypatch, repo_a)
    assert (recipe.id, recipe.version) in _listed()


def test_store_reads_a_database_that_predates_the_retirements_table(tmp_path):
    recipe = _probe()
    store.put_recipe(tmp_path, recipe)
    conn = sqlite3.connect(str(store._db_path(tmp_path)))
    try:
        conn.execute("DROP TABLE tool_recipe_retirements")
        conn.commit()
    finally:
        conn.close()
    assert [r.id for r in store.list_recipes(tmp_path)] == [recipe.id]
    assert store.get_recipe(tmp_path, recipe.id, recipe.version) is not None
    # Retiring migrates additively, then the readers filter it.
    store.retire_recipe(tmp_path, recipe.id, recipe.version, "manager:claude:sess")
    assert store.list_recipes(tmp_path) == []
    assert store.get_recipe(tmp_path, recipe.id, recipe.version) is None


def test_unregister_is_manager_callable_only_and_takes_no_actor(monkeypatch):
    from aiworkhub import server

    profiles = mcp_tool_metadata.MCP_TOOL_PROFILES
    assert dict(profiles[_UNREGISTER]) == dict(profiles["aiworkhub_manager_recipe_register"])
    assert dict(profiles[_UNREGISTER]) == {"manager": mcp_tool_metadata.MCP_VISIBILITY_CALLABLE}
    assert server.mcp_tool_callable(_UNREGISTER, "manager")
    assert not server.mcp_tool_listed(_UNREGISTER, "manager")
    listed = {
        name for name, entry in profiles.items()
        if entry.get("manager") == mcp_tool_metadata.MCP_VISIBILITY_LISTED
    }
    assert len(listed) == mcp_tool_metadata.MANAGER_LISTED_CEILING
    assert _UNREGISTER not in mcp_tool_metadata.MANAGER_LEAN_LISTED

    params = inspect.signature(server.aiworkhub_manager_recipe_unregister).parameters
    assert list(params) == ["recipe_id", "version"]

    monkeypatch.delenv(server.MCP_SURFACE_ENV, raising=False)
    refused = server.manager_call_dispatch(
        _UNREGISTER, {"recipe_id": "project.probe", "version": "1.0.0", "actor": "manager:x:y"}
    )
    assert refused["ok"] is False and refused["reason"] == "unexpected_arguments"


def test_router_reaches_unregister(repo, monkeypatch):
    from aiworkhub import server

    monkeypatch.delenv(server.MCP_SURFACE_ENV, raising=False)
    recipe = _probe()
    assert mrt.register(manifest=_manifest(recipe))["ok"] is True
    reply = server.manager_call_dispatch(
        _UNREGISTER, {"recipe_id": recipe.id, "version": recipe.version}
    )
    assert reply["ok"] is True, reply
    assert (recipe.id, recipe.version) not in _listed()
