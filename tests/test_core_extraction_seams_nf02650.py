"""NF-2026-02650: the create_task extraction keeps every ``core`` seam.

``create_task`` and ``_create_payload_from_card`` moved verbatim from
``core.py`` into ``core_task_create`` to give ``core.py`` ratchet headroom.
``core`` re-binds both names, and the moved ``create_task`` re-binds each
``core`` module-level collaborator on entry; these tests pin that the names
are the identical objects, that the seam tuple is complete, that a patch of
``core`` reaches the moved code, and that the new module never imports
``core`` at import time.
"""

from __future__ import annotations

import ast
import builtins
import inspect
from pathlib import Path
from typing import Any

import pytest

from aiworkhub import core
from aiworkhub import core_task_create

CORE_MAX_LINES = 13000
MOVED_BLOCK_MIN_LINES = 800
MOVED_NAMES = ("_create_payload_from_card", "create_task")
SEAMS: tuple[str, ...] = core_task_create.CREATE_TASK_SEAM_NAMES


def _module_tree() -> ast.Module:
    return ast.parse(Path(str(core_task_create.__file__)).read_text(encoding="utf-8"))


def _function_node(tree: ast.Module, name: str) -> ast.FunctionDef:
    for node in tree.body:
        if isinstance(node, ast.FunctionDef) and node.name == name:
            return node
    raise AssertionError(f"function {name} not found")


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


def _seam_rebinds(fn: ast.FunctionDef) -> list[str]:
    """Names re-bound as ``name = _core.name`` in the function's top-level body."""
    rebinds: list[str] = []
    for stmt in fn.body:
        if (
            isinstance(stmt, ast.Assign)
            and len(stmt.targets) == 1
            and isinstance(stmt.targets[0], ast.Name)
            and isinstance(stmt.value, ast.Attribute)
            and isinstance(stmt.value.value, ast.Name)
            and stmt.value.value.id == "_core"
        ):
            assert stmt.value.attr == stmt.targets[0].id, ast.dump(stmt)
            rebinds.append(stmt.targets[0].id)
    return rebinds


def _annotation_node_ids(fn: ast.FunctionDef) -> set[int]:
    ids: set[int] = set()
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


def _runtime_free(fn: ast.FunctionDef, seams: set[str]) -> set[str]:
    annotation_ids = _annotation_node_ids(fn)
    return {
        node.id for node in ast.walk(fn)
        if isinstance(node, ast.Name)
        and isinstance(node.ctx, ast.Load)
        and id(node) not in annotation_ids
    } - _body_locals(fn, seams) - set(dir(builtins))


def test_core_has_ratchet_headroom() -> None:
    source = Path(str(core.__file__)).read_text(encoding="utf-8")
    assert len(source.splitlines()) <= CORE_MAX_LINES


def test_moved_block_is_at_least_800_lines() -> None:
    moved = sum(
        len(inspect.getsourcelines(getattr(core_task_create, name))[0])
        for name in MOVED_NAMES
    )
    assert moved >= MOVED_BLOCK_MIN_LINES, moved


@pytest.mark.parametrize("name", MOVED_NAMES)
def test_moved_name_is_the_identical_object_on_core(name: str) -> None:
    moved = getattr(core_task_create, name)
    assert getattr(core, name) is moved
    assert moved.__module__ == core_task_create.__name__


def test_every_seam_exists_on_core_and_no_divergent_import_time_capture() -> None:
    assert SEAMS, "CREATE_TASK_SEAM_NAMES"
    assert list(SEAMS) == sorted(set(SEAMS)), "seam tuple must be sorted and unique"
    missing = [name for name in SEAMS if not hasattr(core, name)]
    assert missing == []
    # A module attribute of a seam's name is tolerated only when it is the very
    # object core holds (the annotation import ``Mapping`` and the moved
    # ``_create_payload_from_card``); the body shadows it with the re-bind.
    captured = {
        name for name in SEAMS
        if name in vars(core_task_create)
        and vars(core_task_create)[name] is not getattr(core, name)
    }
    assert captured == set()


def test_seam_tuple_is_the_complete_free_name_set_of_the_moved_body() -> None:
    seams = set(SEAMS)
    tree = _module_tree()
    fn = _function_node(tree, "create_task")

    # The preamble re-binds exactly the declared tuple, once each.
    rebinds = _seam_rebinds(fn)
    assert sorted(rebinds) == sorted(seams)

    builtin_names = set(dir(builtins))
    local_names = _body_locals(fn, seams)
    loads = {
        node.id for node in ast.walk(fn)
        if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load)
    }
    free = loads - local_names - _module_globals(tree) - builtin_names
    assert free <= seams, sorted(free - seams)
    # Stronger: every runtime (non-annotation) load that is not a body local
    # or a builtin must be a seam.  A helper defined at module level in
    # core_task_create itself (``immutable_input_violations``) that core does
    # not hold is a plain global of this module, not a seam; a name core
    # holds is still a seam.
    module_local_helpers = {
        node.name for node in tree.body
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
        and not hasattr(core, node.name)
    }
    runtime_free = _runtime_free(fn, seams) - module_local_helpers
    assert runtime_free <= seams, sorted(runtime_free - seams)
    # No stale seam: every declared name is actually used by the body.
    assert seams <= loads | {"_core"}, sorted(seams - loads)
    # A builtin shadowed on ``core`` must be a seam too.
    shadowed = {n for n in (loads & builtin_names) - local_names if n in vars(core)}
    assert shadowed <= seams, sorted(shadowed - seams)


def test_payload_readback_has_no_core_free_names() -> None:
    fn = _function_node(_module_tree(), "_create_payload_from_card")
    assert _runtime_free(fn, set()) == set()


def test_new_module_does_not_import_core_at_import_time() -> None:
    tree = _module_tree()
    top_level_imports: set[str] = set()
    pending: list[ast.AST] = list(tree.body)
    while pending:
        node = pending.pop()
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            continue  # a function body runs at call time, not import time
        if isinstance(node, ast.ImportFrom):
            top_level_imports.add(node.module or "")
            top_level_imports.update(alias.name for alias in node.names)
        elif isinstance(node, ast.Import):
            top_level_imports.update(alias.name for alias in node.names)
        pending.extend(ast.iter_child_nodes(node))
    assert not {name for name in top_level_imports if name.split(".")[-1] == "core"}


_CREATE_ARGS: tuple[Any, ...] = (
    "NF-02650-SEAM", "title", "runner", "topic", "objective", ["acceptance"], [],
)


class _SeamReached(Exception):
    pass


@pytest.mark.parametrize("entry", ["core", "core_task_create"])
def test_moved_body_observes_a_core_monkeypatch(
    monkeypatch: pytest.MonkeyPatch, entry: str
) -> None:
    seen: list[str] = []

    def _patched_live_manager_identity() -> dict[str, Any]:
        seen.append("identity")
        raise _SeamReached("patched_live_manager_identity")

    monkeypatch.setattr(core, "_live_manager_identity", _patched_live_manager_identity)
    module = core if entry == "core" else core_task_create
    with pytest.raises(_SeamReached, match="patched_live_manager_identity"):
        module.create_task(*_CREATE_ARGS)
    assert seen == ["identity"]


def test_moved_body_returns_a_patched_core_write_gate_refusal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    marker = {"ok": False, "stderr": "patched_canonical_write_gate"}
    gate_calls: list[str] = []

    def _patched_write_gate(command: str) -> dict[str, Any]:
        gate_calls.append(command)
        return marker

    monkeypatch.setattr(core, "_live_manager_identity", lambda: {"provider": "codex"})
    monkeypatch.setattr(core, "_canonical_write_gate", _patched_write_gate)
    assert core.create_task(*_CREATE_ARGS) is marker
    assert core_task_create.create_task(*_CREATE_ARGS) is marker
    assert gate_calls == ["add-card", "add-card"]
