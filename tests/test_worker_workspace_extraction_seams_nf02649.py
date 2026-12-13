"""NF-2026-02649: the validation-authority extraction keeps every monkeypatch seam.

The validation lane / seed closure / trusted-executable block moved out of
``worker_workspace.py`` into ``worker_workspace_validation_authority`` to give
the module ratchet headroom.  ``worker_workspace`` re-binds every moved name,
and each moved function re-binds its runtime free names from the
``worker_workspace`` module object on entry.  These tests pin that every moved
name is the identical object through ``worker_workspace``, that each seam tuple
is exactly the moved body's runtime free-name set, that a patch of
``worker_workspace`` reaches the moved code, and that the new module does not
import ``worker_workspace`` at import time.
"""

from __future__ import annotations

import ast
import builtins
import subprocess
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from aiworkhub import worker_workspace
from aiworkhub import worker_workspace_validation_authority as authority

WORKER_WORKSPACE_MAX_LINES = 13_000

MOVED_NAMES: tuple[str, ...] = (
    "ValidationLanePlan",
    "ValidationLaneRequirement",
    "_LANE_CAPABILITY_BY_OPERATION",
    "_LANE_OS_ONLY_OPERATIONS",
    "_LANE_TOLERATED_EXCEPTIONS",
    "_VERSION_PROBE_RETRY_TIMEOUT_SECONDS",
    "_VERSION_PROBE_TIMEOUT_SECONDS",
    "_authority_receipt_fact",
    "_authority_receipt_file_fingerprint",
    "_declared_validation_targets",
    "_declared_workspace_seed_closure",
    "_direct_trusted_version_fact",
    "_lane_operation_capability",
    "_lane_tolerated_lines",
    "_legacy_worktree_roots",
    "_run_version_probe",
    "_validation_quality_support",
    "_verify_authority_receipt",
    "_verify_authority_receipt_executable",
    "declared_validation_lane_requirements",
    "plan_validation_lane",
    "preflight_validation_capabilities",
    "probe_sandbox_lane_capabilities",
    "trusted_validation_executable_version",
    "trusted_validation_module_version",
    "validation_toolchain_authority",
)
SEAM_TABLE_NAME = "VALIDATION_AUTHORITY_SEAM_NAMES"
MOVED_FUNCTIONS = tuple(sorted(authority.VALIDATION_AUTHORITY_SEAM_NAMES))
# Module dunders resolve from the defining module, never from a seam.
_IMPLICIT_NAMES = set(dir(builtins)) | {"__package__", "__name__", "__file__"}


def _module_tree(module: Any) -> ast.Module:
    return ast.parse(Path(str(module.__file__)).read_text(encoding="utf-8"))


def _top_level_functions(tree: ast.Module) -> dict[str, ast.FunctionDef]:
    return {node.name: node for node in tree.body if isinstance(node, ast.FunctionDef)}


def _module_globals(tree: ast.Module) -> set[str]:
    names: set[str] = set()
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            names.add(node.name)
        elif isinstance(node, (ast.Import, ast.ImportFrom)):
            names.update((alias.asname or alias.name).split(".")[0] for alias in node.names)
        elif isinstance(node, (ast.Assign, ast.AnnAssign)):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            for target in targets:
                names.update(n.id for n in ast.walk(target) if isinstance(n, ast.Name))
    return names


def _defined_names(tree: ast.Module) -> set[str]:
    """Names the module itself defines (imports excluded)."""
    names: set[str] = set()
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            names.add(node.name)
        elif isinstance(node, (ast.Assign, ast.AnnAssign)):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            for target in targets:
                names.update(n.id for n in ast.walk(target) if isinstance(n, ast.Name))
    return names


def _seam_rebinds(fn: ast.FunctionDef) -> list[str]:
    """Names re-bound as ``name = _ww.name`` in the function's top-level body."""
    rebinds: list[str] = []
    for stmt in fn.body:
        if (
            isinstance(stmt, ast.Assign)
            and len(stmt.targets) == 1
            and isinstance(stmt.targets[0], ast.Name)
            and isinstance(stmt.value, ast.Attribute)
            and isinstance(stmt.value.value, ast.Name)
            and stmt.value.value.id == "_ww"
        ):
            assert stmt.value.attr == stmt.targets[0].id, ast.dump(stmt)
            rebinds.append(stmt.targets[0].id)
    return rebinds


def _definition_time_node_ids(fn: ast.FunctionDef) -> set[int]:
    """Annotation and decorator nodes: never evaluated when the body runs."""
    ids: set[int] = set()
    for decorator in fn.decorator_list:
        ids.update(id(sub) for sub in ast.walk(decorator))
    for node in ast.walk(fn):
        for attr in ("annotation", "returns"):
            value = getattr(node, attr, None)
            if isinstance(value, ast.AST):
                ids.update(id(sub) for sub in ast.walk(value))
    return ids


def _body_locals(fn: ast.FunctionDef, seams: set[str]) -> set[str]:
    """Names the original body binds itself -- the seam re-binds excluded."""
    names: set[str] = set()
    for node in ast.walk(fn):
        if isinstance(node, ast.arguments):
            for arg in (*node.posonlyargs, *node.args, *node.kwonlyargs):
                names.add(arg.arg)
            for extra in (node.vararg, node.kwarg):
                if extra is not None:
                    names.add(extra.arg)
        elif isinstance(node, ast.Name) and isinstance(node.ctx, (ast.Store, ast.Del)):
            names.add(node.id)
        elif isinstance(node, ast.ExceptHandler) and node.name:
            names.add(node.name)
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) and node is not fn:
            names.add(node.name)
        elif isinstance(node, (ast.Import, ast.ImportFrom)):
            names.update((alias.asname or alias.name).split(".")[0] for alias in node.names)
    return names - seams


def test_worker_workspace_has_ratchet_headroom() -> None:
    source = Path(str(worker_workspace.__file__)).read_text(encoding="utf-8")
    assert len(source.splitlines()) <= WORKER_WORKSPACE_MAX_LINES


def test_moved_block_is_at_least_800_lines() -> None:
    source = Path(str(authority.__file__)).read_text(encoding="utf-8")
    assert len(source.splitlines()) >= 800


@pytest.mark.parametrize("name", MOVED_NAMES)
def test_moved_name_is_the_identical_object_through_worker_workspace(name: str) -> None:
    assert getattr(worker_workspace, name) is getattr(authority, name)


def test_moved_name_list_is_exactly_what_the_new_module_defines() -> None:
    tree = _module_tree(authority)
    assert _defined_names(tree) - {SEAM_TABLE_NAME} == set(MOVED_NAMES)
    assert set(_top_level_functions(tree)) == set(MOVED_FUNCTIONS)


@pytest.mark.parametrize("func_name", MOVED_FUNCTIONS)
def test_every_seam_resolves_on_worker_workspace_without_divergent_capture(
    func_name: str,
) -> None:
    seams: tuple[str, ...] = authority.VALIDATION_AUTHORITY_SEAM_NAMES[func_name]
    assert list(seams) == sorted(set(seams)), "seam tuple must be sorted and unique"
    missing = [name for name in seams if not hasattr(worker_workspace, name)]
    assert missing == []
    # A same-named attribute here may only be the very object the seam reads.
    diverged = [
        name
        for name in seams
        if name in vars(authority) and vars(authority)[name] is not getattr(worker_workspace, name)
    ]
    assert diverged == []


@pytest.mark.parametrize("func_name", MOVED_FUNCTIONS)
def test_seam_tuple_is_the_complete_free_name_set_of_the_moved_body(func_name: str) -> None:
    seams = set(authority.VALIDATION_AUTHORITY_SEAM_NAMES[func_name])
    tree = _module_tree(authority)
    fn = _top_level_functions(tree)[func_name]

    # The preamble re-binds exactly the declared tuple, once each.
    rebinds = _seam_rebinds(fn)
    assert sorted(rebinds) == sorted(seams)

    local_names = _body_locals(fn, seams)
    definition_time = _definition_time_node_ids(fn)
    loads = {
        node.id
        for node in ast.walk(fn)
        if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load)
    }
    # Annotation-only names resolve from this module's imports and are never
    # evaluated; anything else must be a declared seam.
    free = loads - local_names - _module_globals(tree) - _IMPLICIT_NAMES
    assert free <= seams, sorted(free - seams)

    # Every runtime load that is not a body local or a builtin is a seam, and
    # every seam is a runtime load: the tuple is exactly the free-name set.
    runtime_free = {
        node.id
        for node in ast.walk(fn)
        if isinstance(node, ast.Name)
        and isinstance(node.ctx, ast.Load)
        and id(node) not in definition_time
    } - local_names - _IMPLICIT_NAMES
    assert runtime_free == seams, (sorted(runtime_free - seams), sorted(seams - runtime_free))
    # A builtin shadowed on ``worker_workspace`` must be a seam too (module
    # dunders such as ``__package__`` are per-module, never shadowing).
    shadowed = {
        name
        for name in (loads & set(dir(builtins))) - local_names
        if name in vars(worker_workspace) and not name.startswith("__")
    }
    assert shadowed <= seams, sorted(shadowed - seams)


def test_new_module_does_not_import_worker_workspace_at_import_time() -> None:
    tree = _module_tree(authority)
    import_time: set[str] = set()
    deferred: list[ast.ImportFrom] = []
    for stmt in tree.body:
        for node in ast.walk(stmt):
            if not isinstance(node, (ast.Import, ast.ImportFrom)):
                continue
            names = {alias.name for alias in node.names}
            if isinstance(node, ast.ImportFrom):
                names.add(node.module or "")
            touches = {name for name in names if name.split(".")[-1] == "worker_workspace"}
            if not touches:
                continue
            if isinstance(stmt, ast.FunctionDef):
                assert isinstance(node, ast.ImportFrom), ast.dump(node)
                deferred.append(node)
            else:
                import_time.update(touches)
    assert import_time == set()
    # The deferred form is exactly ``from . import worker_workspace as _ww``.
    for node in deferred:
        assert (node.level, node.module) == (1, None)
        assert [(alias.name, alias.asname) for alias in node.names] == [("worker_workspace", "_ww")]
    assert deferred


def test_trusted_module_version_observes_a_worker_workspace_monkeypatch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: list[tuple[str, tuple[str, ...]]] = []

    def _patched_executable_version(resolved: str, probe_args: tuple[str, ...] = ("--version",)) -> str:
        seen.append((resolved, probe_args))
        return "patched 1.0"

    monkeypatch.setattr(worker_workspace, "trusted_validation_executable_version", _patched_executable_version)

    assert authority.trusted_validation_module_version("/x/python", "ruff") == "patched 1.0"
    assert worker_workspace.trusted_validation_module_version("/x/python", "ruff") == "patched 1.0"
    assert seen == [("/x/python", ("-I", "-m", "ruff", "--version"))] * 2


def test_plan_validation_lane_observes_a_worker_workspace_monkeypatch(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    refusal = worker_workspace.WorkspaceError("patched_backend_refusal")

    def _patched_select_sandbox_backend() -> str:
        raise refusal

    monkeypatch.setattr(worker_workspace, "select_sandbox_backend", _patched_select_sandbox_backend)

    plan = worker_workspace.plan_validation_lane(tmp_path, {})
    assert isinstance(plan, worker_workspace.ValidationLanePlan)
    assert not plan.available
    assert plan.reason == f"{worker_workspace.VALIDATION_UNSUPPORTED_IN_SANDBOX}:{refusal}"


def test_version_probe_observes_patched_timeouts_and_subprocess(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    timeouts: list[int] = []
    sentinel = object()

    def _patched_run(argv: Any, *, timeout: int, **kwargs: Any) -> object:
        timeouts.append(timeout)
        if len(timeouts) == 1:
            raise subprocess.TimeoutExpired(argv, timeout)
        return sentinel

    monkeypatch.setattr(worker_workspace, "_VERSION_PROBE_TIMEOUT_SECONDS", 7)
    monkeypatch.setattr(worker_workspace, "_VERSION_PROBE_RETRY_TIMEOUT_SECONDS", 11)
    monkeypatch.setattr(
        worker_workspace,
        "subprocess",
        SimpleNamespace(run=_patched_run, TimeoutExpired=subprocess.TimeoutExpired),
    )

    assert worker_workspace._run_version_probe(["probe", "--version"], text=True) is sentinel
    assert timeouts == [7, 11]
