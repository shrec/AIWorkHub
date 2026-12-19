"""NF-2026-01729: the GC and vscode_lm extractions keep every monkeypatch seam.

``ProcessManager._gc_finalized_workspace`` and
``ProcessManager._invoke_vscode_lm_worker_tool_bound`` moved into sibling
modules to give ``process_launcher.py`` ratchet headroom.  The moved bodies
re-bind each ``process_launcher`` module-level name on entry; these tests pin
that the seam tuples are complete, that every seam still exists on
``process_launcher``, and that a patch of ``process_launcher`` reaches the moved
code.
"""

from __future__ import annotations

import ast
import builtins
import inspect
import threading
from contextlib import nullcontext
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any

import pytest

from aiworkhub import process_launcher
from aiworkhub import process_launcher_source_evidence as source_evidence
from aiworkhub import process_launcher_vscode_lm_tool as vscode_lm_tool
from aiworkhub import process_launcher_workspace_gc as workspace_gc
from aiworkhub import process_launcher_review_context as review_context
from aiworkhub import process_launcher_accepted_row_restore as accepted_row_restore
from aiworkhub import process_launcher_quality_reviewer as quality_reviewer_cluster
from aiworkhub import process_launcher_research_prompt as research_prompt
from aiworkhub import process_launcher_promotion_guard as promotion_guard

# 13574 -> 13681 (0.12.78): five accepted launch/accept fixes, measured; the
# next extraction ratchets it back down.
# 13681 -> 13795 (0.12.83): the NF-2026-01899 stale-owner reservation
# retirement, measured; the next extraction ratchets it back down.
# 13795 -> 13855 (0.12.84): NF-2026-01911 registry-lock holder + reviewer
# spawn retry (+36) and NF-2026-01929 latest-projection cache fit (+24),
# measured; the next extraction ratchets it back down.
# 13855 -> 13696 (2026-11-02): NF-2026-01812 moved the accepted-row restore
# pair and _prior_reviewer_receipts into process_launcher_accepted_row_restore,
# measured.
# 13696 -> 13748 (2026-11-03): NF-2026-01948 identity_reroute launch (+52)
# landed past the cap and left main red; measured, the next extraction
# ratchets it back down.
# 13748 -> 13754 (2026-11-03): NF-2026-01922 validation_failed auto-rework
# hook (+6) landed past the cap through the installed accept lane that
# skips this ratchet (NF-2026-02020); measured.
# 13754 -> 13753 (2026-11-03): NF-2026-02022 shared out-of-lock re-snapshot
# helper for every reservation caller (net -2 from 13755 at HEAD), measured.
# 13753 -> 13924 (2026-11-13): NF-2026-02248 deferred quality reviewer launch
# (+171), landed by owner-authorised break-glass; extraction owed (follow-up NF).
# 13924 -> 13753 (2026-11-14): NF-2026-02260 moved the reviewer launch
# admission helpers and their state into reviewer_launch_admission, measured.
# 13753 -> 13253 (2026-11-23): NF-2026-02379 moved the quality-reviewer cluster
# into process_launcher_quality_reviewer, measured at 12997 lines.
# 13252 -> 12876 (2026-12-05): NF-2026-02469 moved the read-only research evidence helpers and build_worker_prompt into process_launcher_research_prompt, measured; cap kept for headroom.
# 13253 -> 13273 (2026-12-11): NF-2026-02492 env-skip host stage hook (+12) and
# NF-2026-02615 toolchain receipt auto-refresh hook (+10), reviewed in the same wave
# after NF-2026-02623 (+14) used the headroom; measured, extraction owed (NF-2026-02626).
# 13273 -> 13000 (2026-12-13): NF-2026-02626 moved the promotion version guard, the
# candidate reachability inputs and two control-signal errors into
# process_launcher_promotion_guard, measured at 12792 lines.
PROCESS_LAUNCHER_MAX_LINES = 13000

# (module, function, seam tuple attribute, ProcessManager method)
EXTRACTIONS: tuple[tuple[ModuleType, str, str, str], ...] = (
    (
        workspace_gc,
        "gc_finalized_workspace",
        "GC_FINALIZED_WORKSPACE_SEAM_NAMES",
        "_gc_finalized_workspace",
    ),
    (
        vscode_lm_tool,
        "invoke_vscode_lm_worker_tool_bound",
        "VSCODE_LM_WORKER_TOOL_SEAM_NAMES",
        "_invoke_vscode_lm_worker_tool_bound",
    ),
    (
        review_context,
        "quality_review_caller_context",
        "REVIEW_CONTEXT_SEAM_NAMES",
        "_quality_review_caller_context",
    ),
    (
        accepted_row_restore,
        "accepted_attempt_row",
        "ACCEPTED_ATTEMPT_ROW_SEAM_NAMES",
        "_accepted_attempt_row",
    ),
    (
        accepted_row_restore,
        "restore_buried_accepted_row",
        "ACCEPTED_ROW_RESTORE_SEAM_NAMES",
        "_restore_buried_accepted_row",
    ),
    (
        accepted_row_restore,
        "prior_reviewer_receipts",
        "PRIOR_REVIEWER_RECEIPTS_SEAM_NAMES",
        "_prior_reviewer_receipts",
    ),
    (
        quality_reviewer_cluster,
        "quality_review_prior_findings",
        "QUALITY_REVIEW_PRIOR_FINDINGS_SEAM_NAMES",
        "_quality_review_prior_findings",
    ),
    (
        quality_reviewer_cluster,
        "prepared_quality_review",
        "PREPARED_QUALITY_REVIEW_SEAM_NAMES",
        "_prepared_quality_review",
    ),
    (
        quality_reviewer_cluster,
        "ensure_quality_reviewer_card_bound",
        "ENSURE_QUALITY_REVIEWER_CARD_BOUND_SEAM_NAMES",
        "_ensure_quality_reviewer_card_bound",
    ),
    (
        quality_reviewer_cluster,
        "launch_quality_reviewer",
        "LAUNCH_QUALITY_REVIEWER_SEAM_NAMES",
        "launch_quality_reviewer",
    ),
    (
        quality_reviewer_cluster,
        "cancel_disposed_reviewer_processes",
        "CANCEL_DISPOSED_REVIEWER_PROCESSES_SEAM_NAMES",
        "cancel_disposed_reviewer_processes",
    ),
)
EXTRACTION_IDS = [entry[1] for entry in EXTRACTIONS]


def _module_tree(module: ModuleType) -> ast.Module:
    return ast.parse(Path(str(module.__file__)).read_text(encoding="utf-8"))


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
        elif isinstance(node, ast.If) and isinstance(node.test, ast.Name) and node.test.id == "TYPE_CHECKING":
            # Annotation-only imports resolve annotations, which are never
            # evaluated; a runtime use is still caught by ``runtime_free``.
            for sub in node.body:
                if isinstance(sub, (ast.Import, ast.ImportFrom)):
                    names.update((alias.asname or alias.name).split(".")[0] for alias in sub.names)
    return names


def _module_defs(tree: ast.Module) -> set[str]:
    """Names bound by a def or class at the top level of the extracted module."""
    return {
        node.name
        for node in tree.body
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
    }


def _runtime_free(fn: ast.FunctionDef, local_names: set[str], own_defs: set[str]) -> set[str]:
    """Runtime (non-annotation) loads the moved body takes from its module.

    A name the extracted module defines itself is not an escape and is removed;
    an imported ``process_launcher`` name is still returned, so the seam check
    keeps failing on it.
    """
    annotation_ids = _annotation_node_ids(fn)
    loads = {
        node.id for node in ast.walk(fn)
        if isinstance(node, ast.Name)
        and isinstance(node.ctx, ast.Load)
        and id(node) not in annotation_ids
    }
    return loads - local_names - set(dir(builtins)) - own_defs


def _seam_rebinds(fn: ast.FunctionDef) -> list[str]:
    """Names re-bound as ``name = _pl.name`` in the function's top-level body."""
    rebinds: list[str] = []
    for stmt in fn.body:
        if (
            isinstance(stmt, ast.Assign)
            and len(stmt.targets) == 1
            and isinstance(stmt.targets[0], ast.Name)
            and isinstance(stmt.value, ast.Attribute)
            and isinstance(stmt.value.value, ast.Name)
            and stmt.value.value.id == "_pl"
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


def test_process_launcher_has_ratchet_headroom() -> None:
    source = Path(str(process_launcher.__file__)).read_text(encoding="utf-8")
    assert len(source.splitlines()) <= PROCESS_LAUNCHER_MAX_LINES


@pytest.mark.parametrize(("module", "func_name", "seam_attr", "method"), EXTRACTIONS, ids=EXTRACTION_IDS)
def test_every_seam_exists_on_process_launcher_and_is_not_captured_at_import(
    module: ModuleType, func_name: str, seam_attr: str, method: str
) -> None:
    seams: tuple[str, ...] = getattr(module, seam_attr)
    assert seams, seam_attr
    assert list(seams) == sorted(set(seams)), "seam tuple must be sorted and unique"
    missing = [name for name in seams if not hasattr(process_launcher, name)]
    assert missing == []
    # A module attribute of the same name would be an import-time capture.
    captured = [name for name in seams if name in vars(module)]
    assert captured == []


@pytest.mark.parametrize(("module", "func_name", "seam_attr", "method"), EXTRACTIONS, ids=EXTRACTION_IDS)
def test_seam_tuple_is_the_complete_free_name_set_of_the_moved_body(
    module: ModuleType, func_name: str, seam_attr: str, method: str
) -> None:
    seams = set(getattr(module, seam_attr))
    tree = _module_tree(module)
    fn = _function_node(tree, func_name)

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
    # or a builtin must be a seam -- a module-level import of a
    # ``process_launcher`` name in the new module would otherwise escape.
    # A def/class the extracted module defines itself is not an import, so it
    # is not an escape (see _runtime_free).
    runtime_free = _runtime_free(fn, local_names, _module_defs(tree))
    assert runtime_free <= seams, sorted(runtime_free - seams)
    # No stale seam: every declared name is actually used by the body.
    assert seams <= loads | {"_pl"}, sorted(seams - loads)
    # A builtin shadowed on ``process_launcher`` must be a seam too.
    shadowed = {n for n in (loads & builtin_names) - local_names if n in vars(process_launcher)}
    assert shadowed <= seams, sorted(shadowed - seams)


@pytest.mark.parametrize(("module", "func_name", "seam_attr", "method"), EXTRACTIONS, ids=EXTRACTION_IDS)
def test_process_manager_method_is_a_thin_delegation_with_the_same_signature(
    module: ModuleType, func_name: str, seam_attr: str, method: str
) -> None:
    impl = getattr(module, func_name)
    bound = getattr(process_launcher.ProcessManager, method)
    assert inspect.signature(bound) == inspect.signature(impl)
    method_node = next(
        node
        for cls in _module_tree(process_launcher).body
        if isinstance(cls, ast.ClassDef) and cls.name == "ProcessManager"
        for node in cls.body
        if isinstance(node, ast.FunctionDef) and node.name == method
    )
    statements = [
        stmt for stmt in method_node.body
        if not (isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Constant))
    ]
    assert len(statements) == 1 and isinstance(statements[0], ast.Return)


def test_quality_review_source_evidence_lives_in_its_own_module() -> None:
    impl = source_evidence.quality_review_source_evidence
    bound = process_launcher.ProcessManager.__dict__["_quality_review_source_evidence"]
    assert bound is impl
    assert process_launcher.ProcessManager._quality_review_source_evidence is impl
    assert list(inspect.signature(impl).parameters) == ["self", "workspace", "changed_hashes"]


class _GcSelf:
    """The ``self`` collaborators the GC body touches before ``superseded_reason``."""

    def __init__(self, latest: dict[str, Any]) -> None:
        self._lock = threading.Lock()
        self._latest = latest

    def _active_request_ids(self, latest: dict[str, dict[str, Any]] | None = None) -> set[str]:
        return set()

    def _request_lock(self, request_id: str) -> Any:
        return nullcontext()

    def _request_events(self, request_id: str) -> list[dict[str, Any]]:
        # NF-2026-01730: a direct call re-checks this one request's own history.
        return [self._latest] if request_id == "req-1" else []


def test_gc_moved_body_observes_a_process_launcher_monkeypatch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    state = sorted(process_launcher.GC_CANDIDATE_PROCESS_STATES)[0]
    event = {"state": state, "workspace_retained": True, "retention_rule_version": "v-event"}
    seen: list[tuple[Any, ...]] = []

    def _patched_superseded_reason(*args: Any) -> str:
        seen.append(args)
        return "patched_superseded_reason"

    monkeypatch.setattr(process_launcher, "superseded_reason", _patched_superseded_reason)
    fake = _GcSelf({"state": state, "workspace_retained": True, "retention_rule_version": "v-latest"})

    expected = {"request_id": "req-1", "gc": False, "reason": "patched_superseded_reason"}
    assert workspace_gc.gc_finalized_workspace(fake, "req-1", event) == expected
    # The ProcessManager delegation reaches the same patched object.
    assert process_launcher.ProcessManager._gc_finalized_workspace(fake, "req-1", event) == expected
    assert seen == [(process_launcher.WORKTREE_RETENTION_RULE_VERSION, "v-event", "v-latest")] * 2


class _BridgeSelf:
    def __init__(self, events: list[dict[str, Any]]) -> None:
        self._events = events

    def _request_events(self, request_id: str) -> list[dict[str, Any]]:
        return self._events


def test_vscode_lm_moved_body_observes_a_process_launcher_monkeypatch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    events = [{"marker": "nf01729"}]
    seen: list[list[dict[str, Any]]] = []

    def _patched_split_lifecycle_tail(received: list[dict[str, Any]]) -> tuple[Any, ...]:
        seen.append(received)
        return ({"adapter_id": "patched-not-a-vscode-adapter"}, [])

    monkeypatch.setattr(process_launcher, "split_lifecycle_tail", _patched_split_lifecycle_tail)
    fake = _BridgeSelf(events)
    request_id = "a" * 32

    expected = {"ok": False, "reason": "worker_bridge_adapter_mismatch"}
    assert vscode_lm_tool.invoke_vscode_lm_worker_tool_bound(
        fake, request_id, "aiworkhub_worker_kb_search", {}
    ) == expected
    assert process_launcher.ProcessManager._invoke_vscode_lm_worker_tool_bound(
        fake, request_id, "aiworkhub_worker_kb_search", {}
    ) == expected
    assert seen == [events, events]


class _AcceptedRowSelf:
    """The ``self`` collaborators the accepted-row bodies touch."""

    def __init__(self) -> None:
        self.shown: list[str] = []

    def _show_task(self, task_id: str) -> str:
        self.shown.append(task_id)
        return "card-text"

    def _retention_event(self, event: dict[str, Any], *, disposition: str) -> dict[str, Any]:
        return {"event": event, "disposition": disposition}


def test_accepted_attempt_row_moved_body_observes_a_process_launcher_monkeypatch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: list[tuple[str, str]] = []

    def _patched_parse_card(text: str, task_id: str) -> dict[str, Any]:
        seen.append((text, task_id))
        raise process_launcher.LaunchRejected("patched_parse_card")

    monkeypatch.setattr(process_launcher, "_parse_card", _patched_parse_card)
    fake = _AcceptedRowSelf()
    events = [{"state": "accepted", "accepted": True}]
    metadata = {"task_id": "T-1"}

    for moved in (accepted_row_restore.accepted_attempt_row, process_launcher.ProcessManager._accepted_attempt_row):
        with pytest.raises(process_launcher._PidIdentityUnknownDeferred, match="accepted_card_unreadable"):
            moved(fake, events, metadata, "req-1")
    assert seen == [("card-text", "T-1")] * 2


def test_restore_buried_accepted_row_moved_body_observes_a_process_launcher_monkeypatch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(process_launcher, "_utcnow", lambda: "patched-now")
    fake = _AcceptedRowSelf()
    tail = {"state": "reconcile_pending", "reconciliation_deferred": "bridge_cancel_failed"}
    accepted = {"state": "accepted", "workspace_disposition": "removed", "topic": "code"}
    metadata = {"task_id": "T-1"}

    expected = {
        "event": {
            **accepted,
            "timestamp": "patched-now",
            "restored_over_state": "reconcile_pending",
            "restored_over_reason": "bridge_cancel_failed",
        },
        "disposition": "removed",
    }
    assert accepted_row_restore.restore_buried_accepted_row(fake, tail, accepted, metadata) == expected
    assert process_launcher.ProcessManager._restore_buried_accepted_row(
        fake, tail, accepted, metadata
    ) == expected


def test_prior_reviewer_receipts_moved_body_observes_a_process_launcher_monkeypatch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: list[Any] = []

    def _patched_canonical_db_path(repo: Any) -> str:
        seen.append(repo)
        raise OSError("patched_task_store")

    patched_store = SimpleNamespace(
        canonical_db_path=_patched_canonical_db_path,
        TaskStoreError=process_launcher.task_store.TaskStoreError,
    )
    monkeypatch.setattr(process_launcher, "task_store", patched_store)
    fake = SimpleNamespace(repo="repo-marker")

    assert accepted_row_restore.prior_reviewer_receipts(fake, "TARGET", "req-now") == ([], {})
    assert process_launcher.ProcessManager._prior_reviewer_receipts(fake, "TARGET", "req-now") == ([], {})
    assert seen == ["repo-marker"] * 2


RESEARCH_PROMPT_MOVED_NAMES = (
    "MAX_OWNER_PROMPT_BYTES",
    "MAX_REWORK_TASK_CONTRACT_BYTES",
    "MAX_REWORK_WORKER_PROMPT_BYTES",
    "MAX_RESEARCH_RESULT_BYTES",
    "MAX_TASK_CONTRACT_BYTES",
    "MAX_WORKER_PROMPT_BYTES",
    "_RESEARCH_PLACEHOLDER_RESULTS",
    "_card_is_readonly_quality_review",
    "_card_is_readonly_research",
    "_metadata_is_readonly_research",
    "_readonly_research_contract",
    "_readonly_research_result_evidence",
    "_research_result_text",
    "_research_result_text_is_meaningful",
    "_strip_project_context_receipt_prefix",
    "build_worker_prompt",
)


@pytest.mark.parametrize("name", RESEARCH_PROMPT_MOVED_NAMES)
def test_research_prompt_names_are_the_same_objects_on_both_modules(name: str) -> None:
    assert getattr(process_launcher, name) is getattr(research_prompt, name)


def test_research_prompt_module_does_not_import_process_launcher() -> None:
    imported: set[str] = set()
    for node in ast.walk(_module_tree(research_prompt)):
        if isinstance(node, ast.ImportFrom):
            imported.add(node.module or "")
            imported.update(alias.name for alias in node.names)
        elif isinstance(node, ast.Import):
            imported.update(alias.name for alias in node.names)
    assert not {name for name in imported if name.split(".")[-1] == "process_launcher"}


# NF-2026-02626: the module reads no ``process_launcher`` global, so it is moved
# whole and every name is the same object on both modules (no seam re-bind).
PROMOTION_GUARD_MOVED_NAMES = (
    "PROMOTION_VERSION_REGRESSION_SCHEMA_ID",
    "PromotionVersionRegression",
    "VERSION_ORDER_AHEAD",
    "VERSION_ORDER_EQUAL",
    "VERSION_ORDER_REGRESSED",
    "VERSION_ORDER_UNVERIFIABLE",
    "_MODULE_LEVEL_SYMBOL",
    "_QualityReviewFinalized",
    "_REACHABILITY_MAX_EDGE_ROWS",
    "_RELEASE_VERSION_CORE_RE",
    "_RUNTIME_LITERAL_RE",
    "_ReviewerReservationTerminalized",
    "_VERSION_PROJECTION_FILES",
    "_VERSION_PY_LITERAL_RE",
    "_candidate_changed_symbols",
    "_contained_base_file",
    "_extract_projection_version",
    "_git_base_reader",
    "_promotion_version_fields",
    "_promotion_version_projections",
    "_read_candidate_short_name_edges",
    "_release_version_tuple",
    "_top_level_symbol_dumps",
    "evaluate_promotion_version_regression",
    "refuse_version_regression",
)


@pytest.mark.parametrize("name", PROMOTION_GUARD_MOVED_NAMES)
def test_promotion_guard_names_are_the_same_objects_on_both_modules(name: str) -> None:
    assert getattr(process_launcher, name) is getattr(promotion_guard, name)


def test_promotion_guard_defines_every_moved_callable_itself() -> None:
    defined = {
        node.name
        for node in _module_tree(promotion_guard).body
        if isinstance(node, (ast.FunctionDef, ast.ClassDef))
    }
    launcher_defined = {
        node.name
        for node in _module_tree(process_launcher).body
        if isinstance(node, (ast.FunctionDef, ast.ClassDef))
    }
    moved_callables = {name for name in PROMOTION_GUARD_MOVED_NAMES if callable(getattr(promotion_guard, name))}
    assert moved_callables <= defined
    assert not moved_callables & launcher_defined


def test_promotion_guard_module_does_not_import_process_launcher() -> None:
    imported: set[str] = set()
    for node in ast.walk(_module_tree(promotion_guard)):
        if isinstance(node, ast.ImportFrom):
            imported.add(node.module or "")
            imported.update(alias.name for alias in node.names)
        elif isinstance(node, ast.Import):
            imported.update(alias.name for alias in node.names)
    assert not {name for name in imported if name.split(".")[-1] == "process_launcher"}


def test_promotion_guard_reads_no_process_launcher_global() -> None:
    tree = _module_tree(promotion_guard)
    module_names = _module_globals(tree) | set(dir(builtins))
    bound: set[str] = set()
    loads: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Name):
            (loads if isinstance(node.ctx, ast.Load) else bound).add(node.id)
        elif isinstance(node, ast.arg):
            bound.add(node.arg)
        elif isinstance(node, (ast.ExceptHandler, ast.FunctionDef, ast.ClassDef)) and node.name:
            bound.add(node.name)
    assert loads - module_names - bound == set()


def test_runtime_free_check_rejects_an_imported_name_but_not_an_own_def() -> None:
    """A module-level def of the extracted module passes the stronger check; a
    module-level import of a ``process_launcher`` name still fails it."""
    source = (
        "from aiworkhub.process_launcher import ImportedHelper\n"
        "def own_helper():\n"
        "    return 1\n"
        "def moved(self):\n"
        "    return ImportedHelper(own_helper())\n"
    )
    tree = ast.parse(source)
    fn = _function_node(tree, "moved")
    own_defs = _module_defs(tree)
    assert "own_helper" in own_defs
    assert "ImportedHelper" not in own_defs
    assert _runtime_free(fn, _body_locals(fn, set()), own_defs) == {"ImportedHelper"}
