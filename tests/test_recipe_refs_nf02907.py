"""NF-2026-02907: ``recipe:<id>`` references in validation rows, pipelines, pins and receipts."""

from __future__ import annotations

import sqlite3
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

_SRC = Path(__file__).resolve().parents[1] / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from aiworkhub import recipe_runner, worker_workspace  # noqa: E402
from aiworkhub import tool_recipes as tr  # noqa: E402
from aiworkhub import tool_recipes_store as store  # noqa: E402


def _recipe(recipe_id: str, *argv: object, version: str = "1.0.0", **kwargs: object) -> tr.Recipe:
    tokens = tuple(token if isinstance(token, tr.ArgvSlot) else tr.lit(str(token)) for token in argv)
    return tr.Recipe(id=recipe_id, version=version, task_kind=tr.TaskKind.TEST, argv=tokens, **kwargs)


def _pytest_file_recipe() -> tr.Recipe:
    return _recipe(
        "pytest-file", "python", "-m", "pytest", "-q", tr.slot("path"),
        parameters=(tr.ParamSpec("path", tr.ParamType.PATH, required=True),),
    )


def _resolve_rows(repo: Path, rows: list[str]) -> dict[int, recipe_runner.ValidationRecipeRow]:
    return recipe_runner.resolve_validation_rows(
        repo, rows, error=worker_workspace.WorkspaceError, parse=worker_workspace.validation_argv
    )


def test_validation_row_ref_resolves_pins_and_records_a_receipt(tmp_path: Path) -> None:
    recipe = _pytest_file_recipe()
    store.put_recipe(tmp_path, recipe)
    rows = ["python -m pytest -q tests/test_x.py", "recipe:pytest-file path=tests/test_a.py"]

    resolved = _resolve_rows(tmp_path, rows)

    assert list(resolved) == [1]
    item = resolved[1]
    assert item.command == "python -m pytest -q tests/test_a.py"
    assert item.resolved.resolved_digest == recipe.digest
    assert item.resolved.pinned() == f"recipe:pytest-file@1.0.0#{recipe.digest} path=tests/test_a.py"
    # The pinned spelling resolves to the same command, so a card can carry it.
    assert _resolve_rows(tmp_path, [item.resolved.pinned()])[0].command == item.command
    assert recipe_runner.pin_recipe_ref(tmp_path, rows[1]) == item.resolved.pinned()

    results = [
        {"command": rows[0], "returncode": 0},
        {"command": rows[1], "returncode": 1, "duration_seconds": 0.25},
    ]
    recipe_runner.record_validation_receipts(tmp_path, resolved, results)

    assert "recipe_id" not in results[0]
    assert results[1]["recipe_digest"] == recipe.digest
    assert results[1]["recipe_receipt_persisted"] is True
    stored = store.list_receipts(tmp_path, recipe_id="pytest-file")
    assert [receipt["digest"] for receipt in stored] == [results[1]["recipe_receipt_digest"]]
    assert stored[0]["exit"]["status"] == tr.EXIT_STATUS_COMPLETED
    assert stored[0]["exit"]["exit_code"] == 1
    assert stored[0]["argv"] == ["python", "-m", "pytest", "-q", "tests/test_a.py"]
    usage = store.usage_by_recipe(tmp_path)
    assert [(row["recipe_id"], row["runs"]) for row in usage] == [("pytest-file", 1)]


def test_a_row_skipped_after_a_timeout_records_no_receipt(tmp_path: Path) -> None:
    store.put_recipe(tmp_path, _pytest_file_recipe())
    rows = ["recipe:pytest-file path=tests/test_a.py"]
    resolved = _resolve_rows(tmp_path, rows)
    from aiworkhub import validation_runner

    # The lane's own never-launched row, carrying the timed-out row's fields.
    results = validation_runner.skipped_after_timeout_rows(
        rows, timed_out_command="earlier", carried={"timed_out": True, "returncode": None}
    )

    recipe_runner.record_validation_receipts(tmp_path, resolved, results)

    assert results[0]["recipe_receipt_skipped"] == "not_run"
    assert store.list_receipts(tmp_path) == []


def test_unknown_recipe_id_is_refused_before_any_row_runs(tmp_path: Path) -> None:
    with pytest.raises(tr.RecipeError) as raised:
        recipe_runner.resolve_recipe_ref(tmp_path, "recipe:missing")
    assert raised.value.reason == tr.REASON_UNKNOWN_RECIPE

    # run_validations resolves every recipe row before it selects a sandbox or
    # runs anything, so the refusal names the row and its cause.
    workspace = SimpleNamespace(repo=tmp_path, path=tmp_path)
    with pytest.raises(worker_workspace.WorkspaceError) as refused:
        worker_workspace.run_validations(workspace, ["python -V", "recipe:missing"])
    assert f"validation_recipe_ref_refused:1:{tr.REASON_UNKNOWN_RECIPE}" in str(refused.value)


def test_digest_drift_is_refused(tmp_path: Path) -> None:
    store.put_recipe(tmp_path, _pytest_file_recipe())
    stale = f"recipe:pytest-file@1.0.0#{'0' * 64} path=tests/test_a.py"

    with pytest.raises(tr.RecipeError) as raised:
        recipe_runner.resolve_recipe_ref(tmp_path, stale)
    assert raised.value.reason == recipe_runner.REASON_RECIPE_DIGEST_CHANGED
    workspace = SimpleNamespace(repo=tmp_path, path=tmp_path)
    with pytest.raises(worker_workspace.WorkspaceError) as refused:
        worker_workspace.run_validations(workspace, [stale])
    assert recipe_runner.REASON_RECIPE_DIGEST_CHANGED in str(refused.value)


def test_a_pipeline_pin_drifts_when_an_unversioned_step_recipe_changes(tmp_path: Path) -> None:
    store.put_recipe(tmp_path, _recipe("step-a", "git", "--version"))
    store.put_pipeline(tmp_path, "chain", "1.0.0", [{"recipe_id": "step-a"}])
    pinned = recipe_runner.pin_recipe_ref(tmp_path, "recipe:chain")
    assert recipe_runner.resolve_recipe_ref(tmp_path, pinned).kind == recipe_runner.REF_KIND_PIPELINE

    store.put_recipe(tmp_path, _recipe("step-a", "git", "--version", version="2.0.0"))

    with pytest.raises(tr.RecipeError) as raised:
        recipe_runner.resolve_recipe_ref(tmp_path, pinned)
    assert raised.value.reason == recipe_runner.REASON_RECIPE_DIGEST_CHANGED


def test_a_reference_never_widens_capabilities(tmp_path: Path) -> None:
    store.put_recipe(
        tmp_path, _recipe("writer", "git", "--version", capabilities=(tr.CAPABILITY_WRITE,))
    )
    with pytest.raises(worker_workspace.WorkspaceError) as refused:
        _resolve_rows(tmp_path, ["recipe:writer"])
    assert tr.REASON_UNSUPPORTED_CAPABILITY in str(refused.value)


def test_a_pipeline_is_refused_as_a_single_validation_row(tmp_path: Path) -> None:
    store.put_recipe(tmp_path, _recipe("step-a", "git", "--version"))
    store.put_pipeline(tmp_path, "chain", "1.0.0", [{"recipe_id": "step-a"}])
    with pytest.raises(worker_workspace.WorkspaceError) as refused:
        _resolve_rows(tmp_path, ["recipe:chain"])
    assert recipe_runner.REASON_PIPELINE_NOT_SUPPORTED in str(refused.value)


def test_ref_parser_bounds_and_typed_params(tmp_path: Path) -> None:
    for bad in ("recipe:", "recipe:a b", "recipe:x#abc", "recipe:x k=1 k=2", "recipe:x\nk=1", "lane:x"):
        with pytest.raises(tr.RecipeError) as raised:
            recipe_runner.parse_recipe_ref(bad)
        assert raised.value.reason == recipe_runner.REASON_REF_INVALID
    too_many = "recipe:x " + " ".join(f"p{i}=1" for i in range(recipe_runner.MAX_REF_PARAMS + 1))
    with pytest.raises(tr.RecipeError):
        recipe_runner.parse_recipe_ref(too_many)

    typed = _recipe(
        "typed", "git", tr.slot("count"), tr.slot("flag"), tr.slot("names"),
        parameters=(
            tr.ParamSpec("count", tr.ParamType.INT, required=True, minimum=1, maximum=9),
            tr.ParamSpec("flag", tr.ParamType.BOOL, required=True),
            tr.ParamSpec("names", tr.ParamType.LIST, item_type=tr.ParamType.STR),
        ),
    )
    store.put_recipe(tmp_path, typed)
    resolved = recipe_runner.resolve_recipe_ref(tmp_path, "recipe:typed count=3 flag=true names=a,b")
    assert resolved.steps[0].argv == ("git", "3", "true", "a", "b")
    with pytest.raises(tr.RecipeError) as out_of_range:
        recipe_runner.resolve_recipe_ref(tmp_path, "recipe:typed count=12 flag=true")
    assert out_of_range.value.reason == tr.REASON_OUT_OF_RANGE


def test_pipeline_runs_fail_fast_with_one_combined_receipt(tmp_path: Path) -> None:
    store.put_recipe(tmp_path, _recipe("ok-step", "git", "--version"))
    store.put_recipe(tmp_path, _recipe("bad-step", "git", "no-such-subcommand-nf02907"))
    store.put_recipe(tmp_path, _recipe("never-step", "git", "--version", purpose="never"))
    store.put_pipeline(
        tmp_path, "chain", "1.0.0",
        [{"recipe_id": "ok-step"}, {"recipe_id": "bad-step"}, {"recipe_id": "never-step"}],
    )

    reply = recipe_runner.run_pipeline(tmp_path, "recipe:chain")

    assert reply["status"] == "failed" and reply["failed_step"] == 1
    assert reply["skipped_steps"] == 1 and len(reply["steps"]) == 2
    assert reply["steps"][0]["returncode"] == 0 and reply["steps"][1]["returncode"] != 0
    assert reply["receipt_persisted"] is True
    combined = store.list_pipeline_receipts(tmp_path, pipeline_id="chain")
    assert [item["digest"] for item in combined] == [reply["receipt_digest"]]
    steps = combined[0]["steps"]
    assert [step["state"] for step in steps] == ["ran", "ran", "skipped"]
    for step in steps[:2]:
        assert tr.receipt_digest(step["receipt"]) == step["receipt_digest"]
    # Each step that ran also accrued its own recipe receipt; the skipped one did not.
    assert {receipt["recipe_id"] for receipt in store.list_receipts(tmp_path)} == {
        "ok-step", "bad-step"
    }


def test_nested_pipelines_expand_in_order(tmp_path: Path) -> None:
    store.put_recipe(tmp_path, _recipe("one", "git", "--version"))
    store.put_recipe(tmp_path, _recipe("two", "git", "help"))
    store.put_pipeline(tmp_path, "inner", "1.0.0", [{"recipe_id": "one"}, {"recipe_id": "two"}])
    store.put_pipeline(tmp_path, "outer", "1.0.0", [{"recipe_id": "inner"}, {"recipe_id": "one"}])

    resolved = recipe_runner.resolve_recipe_ref(tmp_path, "recipe:outer")

    assert [step.recipe.id for step in resolved.steps] == ["one", "two", "one"]


def test_a_pipeline_cycle_is_refused_at_write_and_at_resolution(tmp_path: Path) -> None:
    store.put_pipeline(tmp_path, "a", "1.0.0", [{"recipe_id": "b"}])
    with pytest.raises(store.ToolRecipePipelineError) as cycle:
        store.put_pipeline(tmp_path, "b", "1.0.0", [{"recipe_id": "a"}])
    assert cycle.value.reason == store.REASON_PIPELINE_CYCLE
    with pytest.raises(store.ToolRecipePipelineError) as self_cycle:
        store.put_pipeline(tmp_path, "c", "1.0.0", [{"recipe_id": "c"}])
    assert self_cycle.value.reason == store.REASON_PIPELINE_CYCLE

    # A store that holds a cycle anyway (written behind the store's back) is
    # still refused when a reference resolves through it.
    payload = store.pipeline_payload("b", "1.0.0", [{"recipe_id": "a"}])
    conn = sqlite3.connect(store._db_path(tmp_path))
    try:
        conn.execute(
            "INSERT INTO tool_recipe_pipelines VALUES (?,?,?,?,?)",
            ("b", "1.0.0", store.pipeline_digest(payload), tr.canonical_json(payload), "t"),
        )
        conn.commit()
    finally:
        conn.close()
    with pytest.raises(tr.RecipeError) as resolved:
        recipe_runner.resolve_recipe_ref(tmp_path, "recipe:a")
    assert resolved.value.reason == store.REASON_PIPELINE_CYCLE


def test_a_pipeline_id_cannot_shadow_a_recipe_id(tmp_path: Path) -> None:
    store.put_recipe(tmp_path, _recipe("same", "git", "--version"))
    with pytest.raises(store.ToolRecipeStoreConflictError):
        store.put_pipeline(tmp_path, "same", "1.0.0", [{"recipe_id": "other"}])
