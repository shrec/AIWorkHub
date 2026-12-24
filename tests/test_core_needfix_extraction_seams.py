"""NF-2026-02911: the NeedFix extraction keeps every ``core`` seam.

The NeedFix block (``_needfix_store_module`` through
``needfix_reopen_superseded_task_link``, with ``NeedfixListing`` and
``NeedfixCount``) moved verbatim from ``core.py`` into ``core_needfix`` to give
``core.py`` ratchet headroom.  ``core`` re-binds every moved name, and each
moved function re-binds the ``core`` module-level collaborators it reads on
entry.  These tests pin that the names are the identical objects, that the seam
tuple is exactly the moved bodies' free-name set, that a patch of ``core``
reaches the moved code, and that the new module never imports ``core`` at
import time.
"""

from __future__ import annotations

import ast
import builtins
from pathlib import Path
from typing import Any

import pytest

from aiworkhub import core
from aiworkhub import core_needfix

# Core grew deliberately past the original headroom; the repository-wide module
# ceiling (CORE_RATCHET_MAX_LINES below) is the governing limit, this is only a
# local tripwire under it.
CORE_NEEDFIX_MAX_LINES = 12600
CORE_RATCHET_MAX_LINES = 13000
SEAMS: tuple[str, ...] = core_needfix.NEEDFIX_SEAM_NAMES
_TREE = ast.parse(Path(str(core_needfix.__file__)).read_text(encoding="utf-8"))

FUNCTIONS: dict[str, ast.FunctionDef] = {
    node.name: node for node in _TREE.body if isinstance(node, ast.FunctionDef)
}
CLASSES: dict[str, ast.ClassDef] = {
    node.name: node for node in _TREE.body if isinstance(node, ast.ClassDef)
}


def _module_assigned_names() -> set[str]:
    names: set[str] = set()
    for node in _TREE.body:
        if isinstance(node, (ast.Assign, ast.AnnAssign)):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            for target in targets:
                names.update(n.id for n in ast.walk(target) if isinstance(n, ast.Name))
    return names - {"NEEDFIX_SEAM_NAMES"}


# Written directly in core_needfix (NF-2026-02600), never moved out of core, so
# "the identical object on core" does not apply: core holds no such name.
CORE_NEEDFIX_LOCAL_ONLY_NAMES: frozenset[str] = frozenset(
    {"_unlaunched_card_retirer", "retire_unlaunched_card"}
)
MOVED_NAMES: tuple[str, ...] = tuple(
    sorted({*FUNCTIONS, *CLASSES, *_module_assigned_names()} - CORE_NEEDFIX_LOCAL_ONLY_NAMES)
)

# The public NeedFix surface named by the card; pinned explicitly so a name
# silently dropped from the move (or from core's re-bind) fails here.
PUBLIC_NAMES: tuple[str, ...] = (
    "NeedfixCount",
    "NeedfixListing",
    "needfix_accept",
    "needfix_add",
    "needfix_archive",
    "needfix_bodies_bounded",
    "needfix_capture",
    "needfix_convert",
    "needfix_count",
    "needfix_defer",
    "needfix_events",
    "needfix_link_existing_task",
    "needfix_list",
    "needfix_mark_duplicate",
    "needfix_mark_task_planned",
    "needfix_preview_convert",
    "needfix_purge",
    "needfix_recover_conversion_claim",
    "needfix_reject",
    "needfix_reopen_superseded_task_link",
    "needfix_resolve",
    "needfix_resolve_verified",
    "needfix_restore",
    "needfix_show",
    "needfix_triage",
    "needfix_update",
)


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


def _definition_time_node_ids(fn: ast.FunctionDef) -> set[int]:
    """Annotations (never evaluated) and the function's OWN default values and
    decorators (evaluated once, at definition time, against core_needfix's
    globals -- re-binding such a name in the body would only add a dead
    local).  Defaults of nested functions/lambdas run in the body and stay."""
    ids: set[int] = set()
    for node in ast.walk(fn):
        for attr in ("annotation", "returns"):
            value = getattr(node, attr, None)
            if isinstance(value, ast.AST):
                ids.update(id(sub) for sub in ast.walk(value))
    for expr in (*fn.args.defaults, *fn.args.kw_defaults, *fn.decorator_list):
        if expr is not None:
            ids.update(id(sub) for sub in ast.walk(expr))
    return ids


def _bound_names(root: ast.AST) -> set[str]:
    names: set[str] = set()
    for node in ast.walk(root):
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
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) and node is not root:
            names.add(node.name)
        elif isinstance(node, (ast.Import, ast.ImportFrom)):
            names.update((alias.asname or alias.name).split(".")[0] for alias in node.names)
    return names


def _runtime_free(fn: ast.FunctionDef, rebinds: set[str]) -> set[str]:
    """Runtime loads the original body does not bind itself.

    A builtin counts as free only when ``core`` shadows it, so a shadowed
    builtin must be a seam too.
    """
    skip = _definition_time_node_ids(fn)
    loads = {
        node.id for node in ast.walk(fn)
        if isinstance(node, ast.Name)
        and isinstance(node.ctx, ast.Load)
        and id(node) not in skip
    }
    unshadowed_builtins = set(dir(builtins)) - set(vars(core))
    # A module-level name defined in core_needfix itself is a plain global of
    # that module, not a core seam -- but only while core holds no such name.
    local_only = {name for name in CORE_NEEDFIX_LOCAL_ONLY_NAMES if not hasattr(core, name)}
    return loads - (_bound_names(fn) - rebinds) - unshadowed_builtins - local_only


def test_local_only_names_are_defined_in_the_module_and_absent_from_core() -> None:
    assert CORE_NEEDFIX_LOCAL_ONLY_NAMES <= set(FUNCTIONS)
    assert [name for name in CORE_NEEDFIX_LOCAL_ONLY_NAMES if hasattr(core, name)] == []
    assert CORE_NEEDFIX_LOCAL_ONLY_NAMES.isdisjoint(SEAMS)


def test_core_has_ratchet_headroom() -> None:
    source = Path(str(core.__file__)).read_text(encoding="utf-8")
    assert len(source.splitlines()) <= CORE_NEEDFIX_MAX_LINES


def test_core_ratchet_ceiling_was_not_raised() -> None:
    ratchet = Path(__file__).with_name("test_core_extraction_seams_nf02650.py")
    values = [
        node.value.value
        for node in ast.parse(ratchet.read_text(encoding="utf-8")).body
        if isinstance(node, ast.Assign)
        and any(isinstance(t, ast.Name) and t.id == "CORE_MAX_LINES" for t in node.targets)
        and isinstance(node.value, ast.Constant)
    ]
    assert values == [CORE_RATCHET_MAX_LINES]


def test_public_surface_is_part_of_the_move() -> None:
    assert set(PUBLIC_NAMES) <= set(MOVED_NAMES), sorted(set(PUBLIC_NAMES) - set(MOVED_NAMES))
    assert "_needfix_store_module" in MOVED_NAMES
    assert "needfix_reopen_superseded_task_link" in FUNCTIONS


@pytest.mark.parametrize("name", MOVED_NAMES)
def test_moved_name_is_the_identical_object_on_core(name: str) -> None:
    moved = getattr(core_needfix, name)
    assert getattr(core, name) is moved
    if name in FUNCTIONS or name in CLASSES:
        assert moved.__module__ == core_needfix.__name__


def test_every_seam_exists_on_core_and_no_divergent_import_time_capture() -> None:
    assert SEAMS, "NEEDFIX_SEAM_NAMES"
    assert list(SEAMS) == sorted(set(SEAMS)), "seam tuple must be sorted and unique"
    missing = [name for name in SEAMS if not hasattr(core, name)]
    assert missing == []
    # A module attribute of a seam's name is tolerated only when it is the very
    # object core holds (``Mapping``, ``re`` and the moved names themselves).
    captured = {
        name for name in SEAMS
        if name in vars(core_needfix)
        and vars(core_needfix)[name] is not getattr(core, name)
    }
    assert captured == set()


@pytest.mark.parametrize("name", sorted(FUNCTIONS))
def test_each_moved_function_rebinds_exactly_its_runtime_free_names(name: str) -> None:
    fn = FUNCTIONS[name]
    rebinds = _seam_rebinds(fn)
    assert rebinds == sorted(set(rebinds)), "re-binds must be sorted and unique"
    assert set(rebinds) <= set(SEAMS), sorted(set(rebinds) - set(SEAMS))
    # Complete (nothing read from core is left unbound) and not stale.
    assert _runtime_free(fn, set(rebinds)) == set(rebinds)
    if rebinds:
        body = fn.body[1:] if ast.get_docstring(fn) is not None else fn.body
        first = body[0]
        assert isinstance(first, ast.ImportFrom) and first.level == 1 and first.module is None
        assert [(a.name, a.asname) for a in first.names] == [("core", "_core")]


def test_union_of_function_rebinds_is_the_seam_tuple() -> None:
    union = {name for fn in FUNCTIONS.values() for name in _seam_rebinds(fn)}
    assert union == set(SEAMS)


@pytest.mark.parametrize("name", sorted(FUNCTIONS))
def test_definition_time_defaults_are_core_identical_globals(name: str) -> None:
    fn = FUNCTIONS[name]
    names = {
        node.id
        for expr in (*fn.args.defaults, *fn.args.kw_defaults)
        if expr is not None
        for node in ast.walk(expr)
        if isinstance(node, ast.Name)
    } - set(dir(builtins))
    for default_name in names:
        assert default_name in vars(core_needfix), default_name
        assert vars(core_needfix)[default_name] is getattr(core, default_name)


@pytest.mark.parametrize("name", sorted(CLASSES))
def test_moved_classes_read_no_core_names(name: str) -> None:
    cls = CLASSES[name]
    # The classes are not re-binding seams: their methods and bases may read
    # only builtins that core does not shadow.
    method_free: set[str] = set()
    for method in (n for n in cls.body if isinstance(n, ast.FunctionDef)):
        method_free |= _runtime_free(method, set())
    assert method_free == set()
    bases = {n.id for base in cls.bases for n in ast.walk(base) if isinstance(n, ast.Name)}
    assert bases <= set(dir(builtins)) - set(vars(core))


def test_new_module_does_not_import_core_at_import_time() -> None:
    top_level_imports: set[str] = set()
    pending: list[ast.AST] = list(_TREE.body)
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


class _ShowStore:
    def __init__(self) -> None:
        self.calls: list[tuple[Any, str]] = []

    def get_needfix(self, root: Any, needfix_id: str) -> dict[str, Any]:
        self.calls.append((root, needfix_id))
        return {"id": needfix_id, "root": root}


@pytest.mark.parametrize("entry", ["core", "core_needfix"])
def test_moved_body_observes_core_store_and_root_monkeypatch(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, entry: str
) -> None:
    store = _ShowStore()
    monkeypatch.setattr(core, "repo_root", lambda: tmp_path)
    monkeypatch.setattr(core, "_needfix_store_module", lambda: store)
    module = core if entry == "core" else core_needfix
    assert module.needfix_show("NF-SEAM") == {"id": "NF-SEAM", "root": tmp_path}
    assert store.calls == [(tmp_path, "NF-SEAM")]


class _ConvertStore:
    class NeedFixError(Exception):
        pass

    class NeedFixConflictError(Exception):
        pass

    def convert_needfix(
        self, root: Any, needfix_id: str, create_task_fn: Any, *, task_card_builder: Any
    ) -> Any:
        return create_task_fn(
            {"task_id": f"needfix-{needfix_id}", "title": "title", "objective": "objective"}
        )


@pytest.mark.parametrize("entry", ["core", "core_needfix"])
def test_moved_convert_closure_reaches_patched_core_create_task(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, entry: str
) -> None:
    marker = {"ok": True, "patched": "create_task"}
    seen: list[str] = []

    def _fake_create_task(**kwargs: Any) -> dict[str, Any]:
        seen.append(kwargs["task_id"])
        return marker

    monkeypatch.setattr(core, "repo_root", lambda: tmp_path)
    monkeypatch.setattr(core, "_needfix_store_module", lambda: _ConvertStore())
    monkeypatch.setattr(core, "create_task", _fake_create_task)
    module = core if entry == "core" else core_needfix
    assert module.needfix_convert("NF-SEAM", plan_digest="digest") is marker
    assert seen == ["needfix-NF-SEAM"]
