"""Neighbour-test selection: tiers, contract tier and dev budget (NF-2026-02787).

Phase 1 of the ``accept_neighbour_tests`` split: the code that decides WHICH
neighbour tests run -- :func:`select_neighbour_tests`, the contract-gate pin, the
contract tier with its static table, the repository-declared tier rules and their
glob matching, the referencing, direct-importer and primary-test tiers, and the
development budget's cut. Every selected entry is a whole test file.

:mod:`aiworkhub.accept_neighbour_tests` stays the public facade and re-exports
every name defined here, so no caller changes.

Name-resolution rule (shared with :mod:`aiworkhub.neighbour_runner` and
:mod:`aiworkhub.neighbour_evidence`): the facade is the one patch surface. A
moved body binds every neighbour-lane name it reads -- a function, class or
constant of the facade or of a split module, this module included, and the
facade's module aliases (``_advice``, ``_impact``, ``_direct``) -- with one
function-local ``from .accept_neighbour_tests import ...`` executed at call time,
so ``monkeypatch.setattr(accept_neighbour_tests, "_with_referencing", ...)`` (or
``CONTRACT_TIER_RULES``, ``DEV_NEIGHBOUR_BUDGET_FILES``, ...)
keeps intercepting the call and no test is repointed. Only what a definition
evaluates at module load -- the dataclasses, the static rule table and the
constants it and a signature default bind -- is owned here. This module imports
nothing from the package at module load, so there is no import cycle.
"""

from __future__ import annotations

import posixpath
import re
from collections.abc import Iterable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

# No commit history was readable when this was written, so recall at a lower cap
# is unmeasured; the default is the hard ceiling, which keeps every
# highest-scoring neighbour a smaller cap would also keep.
MAX_NEIGHBOUR_TESTS = 12
DEFAULT_NEIGHBOUR_LIMIT = MAX_NEIGHBOUR_TESTS
# NF-2026-02734: the development budget over the SUM of every tier below (measured
# 2026-12-16: 160-257 selected tests, 6981-7132 s finalization runs). A file counts once
# however many of its node ids are selected; a file a declared run collects whole costs
# nothing. What the budget cuts is named in ``deferred_tests``. A fixed constant,
# deliberately not a setting; the release cut still runs the full suite.
DEV_NEIGHBOUR_BUDGET_FILES = 12
DEV_BUDGET_PREFIX = "dev_budget"
# Repository-wide invariants no testmap links to one module; they run whenever
# a src/ module changed and do not count against the neighbour cap.
INVARIANT_TESTS = ("tests/test_module_size_ratchet.py", "tests/test_os_dependency_boundary.py")
# NF-2026-03016: owner's host switch. While this file exists no neighbour test is selected,
# run or swept; delete it once the neighbour tests are refactored.
NEIGHBOUR_TESTS_OFF = ".aiworkhub/config/neighbour_tests.off"
NEIGHBOUR_TESTS_OFF_REASON = "neighbour_tests_disabled"
# NF-2026-02162: the MCP schema-freeze gates (tests/mcp_*.py) run as subprocesses of
# tests/test_mcp_contract_gates.py, so no call-graph lane links a tool-surface change to
# them. Measured: dfa2ea6d changed two tool input schemas in server.py and was accepted
# green while that gate went red (schema_fingerprints_match_frozen). The modules below are
# the ones the freeze scripts (mcp_client_smoke_contract_freeze.py, mcp_stdio_client_smoke.py,
# mcp_stdio_concurrent_client_smoke.py) fingerprint tools/list through: server.py registers
# the tools (``prepare_registration``, ``_stdio_schema_for``) and mcp_tool_metadata.py
# supplies the descriptions, parameter descriptions, aliases and annotations they carry.
# A change to either pins the gate file outside the neighbour cap.
CONTRACT_GATE_TEST = "tests/test_mcp_contract_gates.py"
CONTRACT_GATE_MODULES = ("src/aiworkhub/mcp_tool_metadata.py", "src/aiworkhub/server.py")
# NF-2026-02245: the 0.12.98 wave accepted many cards clean and the release-cut full
# suite then found 51 failures, because the selection above only follows the changed
# module's importers and repository-wide contract tests never ran at accept. This
# static table is the always-run contract tier: when a rule's trigger matches, its
# tests run outside the neighbour cap, each with a ``contract_tier:<rule>:<path>``
# reason. A rule test missing on disk is skipped and named, never a selection failure.
CONTRACT_TIER_PREFIX = "contract_tier"
TIER_TRIGGER_CHANGED = "changed"  # one of ``paths`` is a changed path
TIER_TRIGGER_NEW_RELATIVE_IMPORT = "new_relative_import"  # ``paths`` gained a relative import
TIER_TRIGGER_ADDED_TEST = "added_test"  # a changed tests/**.py file the repo root lacks
# NF-2026-02698: any changed path under one of ``paths``, a root glob (``glob_matches``)
TIER_TRIGGER_TREE_INVENTORY = "tree_inventory"


@dataclass(frozen=True)
class ContractTierRule:
    """One always-run contract rule: a trigger over ``paths`` selects ``tests``."""

    rule: str
    trigger: str
    paths: tuple[str, ...]
    tests: tuple[str, ...]
    # NF-2026-03371: False keeps the rule out of contract_tier_drift, the accept-time drift
    # that feeds accept_revalidation._select and union_run_reuse. Only a rule whose paths
    # are package-wide sets it: the guards run on the candidate of every accept that changes
    # the package, so a clash of two accepted changes shows at the next one, and the
    # validated receipt reuse stays.
    drift: bool = True


CONTRACT_TIER_RULES: tuple[ContractTierRule, ...] = (
    # NF-2026-02881: the import budget and the tool-description references depend on
    # server.py as a whole (its eager imports, every registered description), never on one
    # name an importer reads, so no edge links a server.py change to them: structural pins.
    ContractTierRule(
        "tool_surface",
        TIER_TRIGGER_CHANGED,
        CONTRACT_GATE_MODULES,
        (
            "tests/test_mcp_tool_metadata_tdqs.py",
            "tests/test_stdio_tools_list_parity_nf01642.py",
            "tests/test_server_import_budget_nf01988.py",
            "tests/test_mcp_tool_description_refs_nf02138.py",
        ),
    ),
    ContractTierRule(
        "readme",
        TIER_TRIGGER_CHANGED,
        ("README.md", "vscode-extension/README.md"),
        ("tests/test_public_docs.py", "tests/test_release_metadata.py"),
    ),
    ContractTierRule(
        "worker_workspace_import",
        TIER_TRIGGER_NEW_RELATIVE_IMPORT,
        ("src/aiworkhub/worker_workspace.py",),
        ("tests/test_worker_workspace.py",),
    ),
    ContractTierRule(
        "host_path_guard",
        TIER_TRIGGER_ADDED_TEST,
        (),
        ("tests/test_no_host_paths_in_tracked_files_nf01061.py",),
    ),
    # NF-2026-02698: a tree-scanning guard has no import edge to the file it judges (the
    # wall-clock inventory parses every tests/*.py: b5124fe7 added a raw ``elapsed < 2.0``
    # bound and passed accept). Any changed, added or deleted path under its scanned root
    # selects it; ``paths`` are root globs (``glob_matches``), not exact paths.
    ContractTierRule(
        "tree_inventory",
        TIER_TRIGGER_TREE_INVENTORY,
        ("tests/*.py",),
        ("tests/test_wall_clock_bounds_nf02548.py",),
    ),
    # NF-2026-02784: guards that read a file as data have no import edge to it, so the
    # neighbour set never ran them (0.13.38 cut: four accepted cards broke four guards).
    # A changed conftest is read as source by the fan-out and git-env scrub guards.
    ContractTierRule(
        "conftest_shape",
        TIER_TRIGGER_CHANGED,
        ("tests/conftest.py",),
        (
            "tests/test_impact_conftest_fanout_nf02691.py",
            "tests/test_conftest_git_env_scrub_nf02744.py",
        ),
    ),
    # The rendered per-client startup text is compared with the policy source by the
    # alignment drift test; the policy docs and the renderers feed that comparison.
    ContractTierRule(
        "policy_render",
        TIER_TRIGGER_CHANGED,
        (
            "docs/AIWORKHUB_TOOL_USE_POLICY.md",
            "CLAUDE.md",
            "AGENTS.md",
            "scripts/sync_aiworkhub_tool_policy.py",
            "src/aiworkhub/agent_tool_instructions.py",
        ),
        ("tests/test_aiworkhub_tool_policy_alignment.py",),
    ),
    # The launch_isolated traverse/read grants are asserted by its own contract test
    # through the grant builders, not through an import of the changed module.
    ContractTierRule(
        "sandbox_grant",
        TIER_TRIGGER_CHANGED,
        (
            "src/aiworkhub/windows_appcontainer.py",
            "src/aiworkhub/process_launcher_launch_isolated.py",
        ),
        ("tests/test_process_launcher_launch_isolated.py",),
    ),
    # NF-2026-02881: the worker MCP's import budget and the per-profile tool-description
    # references import the worker server whole in a child interpreter: no edge reaches them.
    ContractTierRule(
        "worker_mcp_structural",
        TIER_TRIGGER_CHANGED,
        ("src/aiworkhub/worker_ai_tools_mcp.py",),
        (
            "tests/test_worker_mcp_import_budget_nf02050.py",
            "tests/test_mcp_tool_description_refs_nf02138.py",
        ),
    ),
    # NF-2026-02881: the selector is a global invalidator the map never records, so a change
    # to it always decides through the structural lane, whose direct tier drops an importer
    # the testmap does not rank (0.13.42: the non-Python neighbour test, which drives the
    # selector through the facade). Its own contract tests run whenever it changes.
    ContractTierRule(
        "selector_contract",
        TIER_TRIGGER_CHANGED,
        (
            "src/aiworkhub/test_impact_select.py",
            "src/aiworkhub/neighbour_select.py",
            "src/aiworkhub/accept_neighbour_tests.py",
        ),
        (
            "tests/test_impact_contract_neighbours_nf02645.py",
            "tests/test_test_impact_recorded_head_nf02542.py",
            "tests/test_neighbour_select_split_nf02787.py",
            "tests/test_accept_neighbour_non_python_nf02298.py",
            "tests/test_neighbour_selection_gap_nf02881.py",
        ),
    ),
    # NF-2026-03371: the package-walking guards read every src/aiworkhub/*.py module as data
    # and have no import edge to any of them, so a change to any module runs them. Appended
    # last: every earlier rule selects exactly what it did before.
    ContractTierRule(
        "source_inventory",
        TIER_TRIGGER_TREE_INVENTORY,
        ("src/aiworkhub/*.py",),
        (
            "tests/test_source_inventory_guards.py",
            "tests/test_ctypes_structures_module_scope_nf02348.py",
            "tests/test_file_replace_rule_nf03194.py",
            "tests/test_manager_host_launch_plan.py",
            "tests/test_module_size_ratchet.py",
            "tests/test_no_sandbox_drive_nf01023.py",
            "tests/test_no_select_select_fd_ceiling_nf02687.py",
            "tests/test_orphan_symbol_decisions.py",
            "tests/test_package_gate_surface_nf01216.py",
            "tests/test_provider_registry_rm00082.py",
            "tests/test_repo_policy.py",
            "tests/test_sparse_seed_tool_guard_nf01886.py",
        ),
        drift=False,
    ),
)
# NF-2026-01947: a test that loads a changed module by path ("<stem>.py") has no
# testmap import edge, and a NAME_MAX_LINES ratchet on a module with many related
# tests can rank below the neighbour cap. Both run whenever their module changed,
# outside the neighbour cap and under their own ceiling.
MAX_REFERENCING_TESTS = 12
REFERENCING_SCAN_MAX_BYTES = 1024 * 1024
# The ``referencing_reason`` prefix of a failed scan; the dev budget then cuts nothing.
REFERENCING_SCAN_FAILED = "referencing_scan_failed"
# ``accept_neighbour_tests._impact_tests`` (the release cut's argv folding) keeps its one
# argv under the 32767-character Windows command line; node ids fold to files first.
MAX_IMPACT_COMMAND_CHARS = 24_000


@dataclass(frozen=True)
class NeighbourSelection:
    """The ranked neighbour tests for one candidate, or why there are none."""

    tests: tuple[str, ...]
    reason: str
    limit: int
    production_paths: tuple[str, ...] = ()
    related_count: int = 0
    invariant: tuple[str, ...] = ()
    referencing: tuple[str, ...] = ()
    referencing_omitted: int = 0
    referencing_reason: str = ""
    # NF-2026-02162: the pinned MCP contract gate and why it was added.
    contract_gate: tuple[str, ...] = ()
    contract_gate_reason: str = ""
    # NF-2026-02245: the contract-tier tests added, each row {"test", "reason"}; the
    # rule tests missing on disk, each row {"test", "reason"}; or why the tier failed.
    contract_tier: tuple[str, ...] = ()
    contract_tier_reasons: tuple[Mapping[str, str], ...] = field(default=())
    contract_tier_skipped: tuple[Mapping[str, str], ...] = field(default=())
    contract_tier_reason: str = ""
    # NF-2026-02390: the tests that directly import a changed module, outside ``limit``;
    # how many direct importers ``DIRECT_IMPORTER_CAP`` left out, and why. The tier is
    # additive: ``direct_added`` counts the ones appended because no other lane held them.
    direct: tuple[str, ...] = ()
    direct_omitted: int = 0
    direct_reason: str = ""
    direct_added: int = 0
    # NF-2026-02695: the changed modules' primary test files appended last, outside
    # ``limit``, because no declared run or entry covered them; why, or why it failed.
    primary_test: tuple[str, ...] = ()
    primary_test_reason: str = ""
    # The collected test files the candidate added or changed: a run that only skips
    # them records them as ``unexecuted``. Bookkeeping, not part of the selection.
    changed_tests: tuple[str, ...] = field(default=(), compare=False)
    # NF-2026-02734: the entries DEV_NEIGHBOUR_BUDGET_FILES cut (sorted, exact ids), the
    # budget applied, the files the kept entries cost, and why the budget could not be
    # applied (the selection then runs uncut). The tier tuples above keep recording what
    # each tier selected, deferred entries included.
    deferred_tests: tuple[str, ...] = ()
    budget_files: int = field(default=0, compare=False)
    budget_used_files: int = field(default=0, compare=False)
    budget_reason: str = field(default="", compare=False)
    # NF-2026-03292: the ordering the reach tier was cut by, named for the evidence.
    budget_order: str = field(default="", compare=False)
    # NF-2026-02777: the collected tests pinned because their text binds a changed
    # ``src/`` module's ``<STEM>_MAX_LINES`` ratchet, each row {"test", "reason",
    # "path"}. A pin is never cut by MAX_REFERENCING_TESTS, the dev budget or partial
    # reuse; it may sit in any tier, so this records, and its effect is in ``tests``.
    structural_reference: tuple[str, ...] = field(default=(), compare=False)
    structural_reference_reasons: tuple[Mapping[str, str], ...] = field(
        default=(), compare=False
    )
    # NF-2026-02951: the entries of ``tests`` dropped because their file is missing under
    # ``candidate_root`` (the run tree), exact ids; or why that filter failed.
    absent_in_tree: tuple[str, ...] = ()
    absent_in_tree_reason: str = ""

    def evidence(self) -> dict[str, Any]:
        ranked = (
            len(self.tests)
            + len(self.absent_in_tree)  # NF-2026-02951: dropped late, still ranked
            + len(self.deferred_tests)
            - self.direct_added
            - len(self.invariant)
            - len(self.contract_gate)
            - len(self.contract_tier)
            - len(self.referencing)
            - len(self.primary_test)
        )
        record: dict[str, Any] = {
            "selected": list(self.tests),
            "limit": self.limit,
            "production_paths": list(self.production_paths),
            "related_count": self.related_count,
            "omitted": max(0, self.related_count - ranked),
            "deferred_tests": list(self.deferred_tests),
            "deferred_count": len(self.deferred_tests),
            "budget_files": self.budget_files,
        }
        if self.deferred_tests:
            record["budget_used_files"] = self.budget_used_files
        if self.budget_reason:
            record["budget_reason"] = self.budget_reason
        if self.budget_order:
            record["budget_order"] = self.budget_order
        if self.direct or self.direct_omitted:
            record["direct"] = list(self.direct)
            record["direct_omitted"] = self.direct_omitted
        if self.direct_reason:
            record["direct_reason"] = self.direct_reason
        if self.invariant:
            record["invariant"] = list(self.invariant)
        if self.contract_gate:
            record["contract_gate"] = list(self.contract_gate)
        if self.contract_gate_reason:
            record["contract_gate_reason"] = self.contract_gate_reason
        if self.contract_tier:
            record["contract_tier"] = list(self.contract_tier)
            record["contract_tier_reasons"] = [dict(row) for row in self.contract_tier_reasons]
        if self.contract_tier_skipped:
            record["contract_tier_skipped"] = [dict(row) for row in self.contract_tier_skipped]
        if self.contract_tier_reason:
            record["contract_tier_reason"] = self.contract_tier_reason
        if self.referencing or self.referencing_omitted:
            record["referencing"] = list(self.referencing)
            record["referencing_omitted"] = self.referencing_omitted
        if self.referencing_reason:
            record["referencing_reason"] = self.referencing_reason
        if self.structural_reference:
            record["structural_reference"] = list(self.structural_reference)
            record["structural_reference_reasons"] = [
                dict(row) for row in self.structural_reference_reasons
            ]
        if self.primary_test:
            record["primary_test"] = list(self.primary_test)
        if self.primary_test_reason:
            record["primary_test_reason"] = self.primary_test_reason
        if self.reason:
            record["reason"] = self.reason
        if self.absent_in_tree:
            record["absent_in_tree"] = list(self.absent_in_tree)
        if self.absent_in_tree_reason:
            record["absent_in_tree_reason"] = self.absent_in_tree_reason
        return record


def select_neighbour_tests(
    repo_root: Path | str,
    changed_paths: Iterable[Any],
    declared_commands: Sequence[str],
    *,
    limit: int = DEFAULT_NEIGHBOUR_LIMIT,
    candidate_root: Path | str | None = None,
) -> NeighbourSelection:
    """Select the neighbour tests of ``changed_paths`` that ``declared_commands`` miss.

    Every selected entry is a whole test file. With a changed ``src/`` module,
    ``INVARIANT_TESTS``, the MCP contract gate, the contract tier and the tests that
    load a changed module by path or ratchet its size are selected, outside ``limit``;
    only the ratchet tests are pinned past every later cap and budget (NF-2026-02777,
    ``structural_reference``). Only test files present under ``repo_root`` are kept.
    Never raises.

    NF-2026-02390: the tests that directly import a changed module (``direct``)
    follow, outside ``limit`` under ``DIRECT_IMPORTER_CAP`` with any overflow in
    ``direct_omitted``/``direct_reason``. The tier is strictly additive: every entry
    above stays as it was, and only the importers no entry already covers are appended.

    NF-2026-02695: each changed module's primary test file
    (``tests/test_<stem>.py``) present under ``repo_root`` is appended whole after
    every other tier, outside ``limit``, unless a declared run or an entry already
    covers it (``primary_test``/``primary_test_reason``).

    NF-2026-02734: the composed selection is then cut to
    :data:`DEV_NEIGHBOUR_BUDGET_FILES` files over the SUM of every tier above
    (:func:`_with_dev_budget`); no tier is removed, and the cut entries are named in
    ``deferred_tests``. Under budget ``tests`` is unchanged. A selection that holds no
    test then says ``no_related_tests``.
    """
    from .accept_neighbour_tests import (
        CONTRACT_TIER_PREFIX,
        PRIMARY_TEST_PREFIX,
        REFERENCING_SCAN_FAILED,
        _advice,
        _bounded_limit,
        _changed_tests,
        _direct_importers,
        _empty,
        _production_paths,
        _with_contract_gates,
        _with_contract_tier,
        _with_dev_budget,
        _with_direct,
        _with_invariants,
        _with_primary_tests,
        _with_referencing,
    )

    bounded = _bounded_limit(limit)
    if (Path(repo_root) / NEIGHBOUR_TESTS_OFF).is_file():
        return _empty(NEIGHBOUR_TESTS_OFF_REASON, bounded)
    try:
        changed_paths = tuple(changed_paths)
    except Exception:  # an unreadable path list selects through no tier, never raises
        changed_paths = ()
    try:
        if bounded == 0:
            selection = _empty("neighbour_limit_zero", bounded)
        elif not (production := _production_paths(changed_paths)):
            selection = _empty("no_changed_production_python", bounded)
        else:
            consulted = tuple(production[: _advice.MAX_PRODUCTION_PATHS])
            selection = _empty("", bounded, production_paths=consulted)
    except Exception as exc:  # the selection is evidence-gathering: it records, never raises
        selection = _empty(f"neighbour_selection_failed:{type(exc).__name__}", bounded)
    try:
        selection = _with_invariants(Path(repo_root), selection, changed_paths, declared_commands)
    except Exception:  # the invariant addition must never turn a selection into a raise
        pass
    try:
        selection = _with_contract_gates(
            Path(repo_root), selection, changed_paths, declared_commands
        )
    except Exception as exc:  # a failed pin is named in the evidence, never silently absent
        failed = f"contract_gate_failed:{type(exc).__name__}"
        selection = replace(selection, contract_gate_reason=failed)
    try:
        selection = _with_contract_tier(
            Path(repo_root), selection, changed_paths, declared_commands, candidate_root
        )
    except Exception as exc:  # NF-2026-02245: a failed tier is named, never silently absent
        failed = f"{CONTRACT_TIER_PREFIX}_failed:{type(exc).__name__}"
        selection = replace(selection, contract_tier_reason=failed)
    try:
        selection = _with_referencing(
            Path(repo_root), selection, changed_paths, declared_commands, candidate_root
        )
    except Exception as exc:  # nor the referencing scan: it names its failure and adds nothing
        reason = f"{REFERENCING_SCAN_FAILED}:{type(exc).__name__}"
        selection = replace(selection, referencing_reason=reason)
    selection = replace(selection, changed_tests=_changed_tests(changed_paths))
    try:
        # NF-2026-02976: a pinned structural reference (a ratchet test of a changed
        # module) is never cut by the hub cap.
        direct, direct_omitted, direct_reason = _direct_importers(
            Path(repo_root), changed_paths, declared_commands, bounded,
            pinned=frozenset(
                str(entry).split("::", 1)[0] for entry in selection.structural_reference
            ),
        )
        selection = _with_direct(selection, direct, direct_omitted, direct_reason)
    except Exception as exc:  # a failed scan keeps the selection and is named, never silent
        selection = replace(selection, direct_reason=f"direct_scan_failed:{type(exc).__name__}")
    try:
        # NF-2026-02695: last, so it appends only what every tier above left uncovered.
        selection = _with_primary_tests(
            Path(repo_root), selection, changed_paths, declared_commands
        )
    except Exception as exc:  # a failed tier keeps the selection and is named, never silent
        failed = f"{PRIMARY_TEST_PREFIX}_failed:{type(exc).__name__}"
        selection = replace(selection, primary_test_reason=failed)
    # NF-2026-02734: the development budget orders and cuts the composed selection.
    selection = _with_dev_budget(
        selection, changed_paths, declared_commands,
        repo_root=repo_root, candidate_root=candidate_root,
    )
    if not selection.tests and not selection.reason:
        selection = replace(selection, reason="no_related_tests")
    if candidate_root is None:
        return selection
    # NF-2026-02951: LAST, after every tier and the budget. The run executes inside
    # ``candidate_root``; a test file canonical gained after the snapshot was sealed is
    # absent there and pytest would exit 4 on it, so it is dropped and named.
    try:
        root = Path(candidate_root)
        kept: list[str] = []
        absent: list[str] = []
        from .accept_neighbour_tests import _native

        for entry in selection.tests:
            # A native-test: / native-refused: entry names no file: it is kept whatever is on disk.
            if _native.is_native_entry(entry):
                kept.append(entry)
                continue
            file_part = str(entry).split("::", 1)[0]
            (kept if (root / file_part).exists() else absent).append(entry)
        if absent:
            selection = replace(selection, tests=tuple(kept), absent_in_tree=tuple(absent))
    except Exception as exc:  # the filter names its failure and keeps the selection, never raises
        selection = replace(
            selection, absent_in_tree_reason=f"absent_in_tree_failed:{type(exc).__name__}"
        )
    return selection


# NF-2026-02734: the budget's fill order; a file takes the first tier any of its
# entries belongs to. The referencing tier (a test loading or ratcheting a changed
# module by its path) names the changed module as directly as an importer does, so
# it fills beside direct. An entry no tier claims fills last.
_BUDGET_TIER_CHANGED = 0  # candidate-changed tests, each changed module's primary test
_BUDGET_TIER_REACH = 1  # direct importers, referencing
_BUDGET_TIER_INVARIANT = 2  # INVARIANT_TESTS, contract gate, contract tier
_BUDGET_TIER_RANKED = 3  # an entry no tier above claims


def _apply_dev_budget(
    selection: NeighbourSelection,
    changed_paths: Iterable[Any],
    declared_commands: Sequence[str],
    *,
    repo_root: Path | str | None = None,
    candidate_root: Path | str | None = None,
) -> NeighbourSelection:
    from .accept_neighbour_tests import (
        _BUDGET_TIER_CHANGED,
        _BUDGET_TIER_INVARIANT,
        _BUDGET_TIER_RANKED,
        _BUDGET_TIER_REACH,
        DEV_BUDGET_PREFIX,
        DEV_NEIGHBOUR_BUDGET_FILES,
        REFERENCING_SCAN_FAILED,
        _advice,
        _changed_tests,
        _entry_file,
        _primary_test_path,
        _production_paths,
        _pytest_whole_files,
    )
    from .neighbour_symbol_order import reach_symbol_scores

    budget = DEV_NEIGHBOUR_BUDGET_FILES
    first_tier: dict[str, int] = {}

    def claim(entries: Iterable[str], tier: int) -> None:
        for entry in entries:
            file = _entry_file(str(entry))
            first_tier[file] = min(first_tier.get(file, tier), tier)

    primaries = [_primary_test_path(path) for path in _production_paths(changed_paths)]
    claim((*_changed_tests(changed_paths), *primaries, *selection.primary_test),
          _BUDGET_TIER_CHANGED)
    claim((*selection.direct, *selection.referencing), _BUDGET_TIER_REACH)
    claim((*selection.invariant, *selection.contract_gate, *selection.contract_tier),
          _BUDGET_TIER_INVARIANT)
    order: dict[str, int] = {}
    for entry in selection.tests:
        order.setdefault(_entry_file(entry), len(order))
    whole = _pytest_whole_files(declared_commands)
    cost = {file: 0 if _advice._covers(whole, file) else 1 for file in order}
    total = sum(cost.values())
    if total <= budget:
        return replace(selection, budget_files=budget, budget_used_files=total)
    if selection.referencing_reason.startswith(REFERENCING_SCAN_FAILED):
        # NF-2026-02777: the scan that finds the pins failed, so which entries are pinned
        # is unknown: the selection runs uncut rather than risk deferring one.
        return replace(
            selection, budget_files=budget, budget_used_files=total,
            budget_reason=f"{DEV_BUDGET_PREFIX}_skipped:{REFERENCING_SCAN_FAILED}",
        )
    # NF-2026-03292: the reach tier is ordered by changed-symbol score, then selection order.
    reach = tuple(file for file in order if first_tier.get(file) == _BUDGET_TIER_REACH)
    scores, budget_order = reach_symbol_scores(
        repo_root, candidate_root, _production_paths(changed_paths), reach
    )
    ranked = sorted(
        order,
        key=lambda file: (
            first_tier.get(file, _BUDGET_TIER_RANKED),
            -scores.get(file, 0),
            order[file],
        ),
    )
    kept: set[str] = set()
    used = 0
    for file in ranked:
        if cost[file] == 0 or used + cost[file] <= budget:
            kept.add(file)
            used += cost[file]
    # NF-2026-02777: a pinned structural reference is never cut. NF-2026-02784: nor is a
    # contract-tier guard (a wide reach ranked it below the budget and deferred the
    # wall-clock guard an added test selected). Kept after the fill above, so every
    # other file is kept or deferred exactly as without the pin.
    pinned = {
        _entry_file(entry)
        for entry in (*selection.structural_reference, *selection.contract_tier)
    }
    for file in ranked:
        if file in pinned and file not in kept:
            kept.add(file)
            used += cost[file]
    tests = tuple(entry for entry in selection.tests if _entry_file(entry) in kept)
    deferred = tuple(sorted(entry for entry in selection.tests if _entry_file(entry) not in kept))
    return replace(
        selection, tests=tests, deferred_tests=deferred,
        budget_files=budget, budget_used_files=used, budget_order=budget_order,
    )


def _with_contract_gates(
    root: Path,
    selection: NeighbourSelection,
    changed_paths: Iterable[Any],
    declared_commands: Sequence[str],
) -> NeighbourSelection:
    """NF-2026-02162: pin the MCP schema-freeze gate when a tool-surface module changed.

    The whole gate file is appended outside the neighbour cap, so the cap never drops
    it. A gate the declared validation already names is not run twice; a gate file
    missing from ``root`` is named.
    """
    from .accept_neighbour_tests import (
        CONTRACT_GATE_MODULES,
        CONTRACT_GATE_TEST,
        _advice,
        _production_paths,
    )

    if selection.limit == 0:
        return selection
    surface = tuple(
        path for path in _production_paths(changed_paths) if path in CONTRACT_GATE_MODULES
    )
    if not surface:
        return selection
    from .accept_neighbour_tests import _pytest_whole_files

    named = _pytest_whole_files(declared_commands)
    if _advice._covers(named, CONTRACT_GATE_TEST):
        return selection
    if not (root / CONTRACT_GATE_TEST).is_file():
        return replace(
            selection, contract_gate_reason=f"contract_gate_missing:{CONTRACT_GATE_TEST}"
        )
    reason = "contract_gate:" + ",".join(path.rsplit("/", 1)[-1] for path in surface)
    return replace(
        selection,
        tests=selection.tests + (CONTRACT_GATE_TEST,),
        contract_gate=(CONTRACT_GATE_TEST,),
        contract_gate_reason=reason,
    )


def _tier_trigger(
    rule: ContractTierRule,
    root: Path,
    changed: Sequence[str],
    candidate_root: Path | str | None,
) -> str:
    """The changed path(s) that trigger ``rule``, as one bounded reason token, or ``""``."""
    from .accept_neighbour_tests import (
        TIER_TRIGGER_ADDED_TEST,
        TIER_TRIGGER_CHANGED,
        TIER_TRIGGER_NEW_RELATIVE_IMPORT,
        TIER_TRIGGER_TREE_INVENTORY,
        _is_added_test,
        _relative_import_change,
        _under_any_root,
    )

    if rule.trigger == TIER_TRIGGER_CHANGED:
        hits = [path for path in changed if path in rule.paths]
    elif rule.trigger == TIER_TRIGGER_NEW_RELATIVE_IMPORT:
        hits = []
        for path in changed:
            if path not in rule.paths:
                continue
            state = _relative_import_change(root, path, candidate_root)
            if state == TIER_TRIGGER_NEW_RELATIVE_IMPORT:
                hits.append(path)
            elif state:
                hits.append(f"{path}#{state}")
    elif rule.trigger == TIER_TRIGGER_ADDED_TEST:
        hits = [path for path in changed if _is_added_test(root, path, candidate_root)]
    elif rule.trigger == TIER_TRIGGER_TREE_INVENTORY:
        # NF-2026-02698: any changed, added or deleted path under a scanned root.
        hits = [path for path in changed if _under_any_root(path, rule.paths)]
    else:  # an unknown trigger is a table defect: name it rather than skip the rule
        raise ValueError(f"unknown contract tier trigger: {rule.trigger}")
    if not hits:
        return ""
    return hits[0] if len(hits) == 1 else f"{hits[0]}+{len(hits) - 1}"


class TierRuleError(ValueError):
    """A declared contract-tier rule that is malformed; the message names the cause."""


def _segment_matches(pattern: str, text: str) -> bool:
    """One path segment against one glob segment; ``*`` matches any run within it.

    The two-pointer wildcard walk: it remembers only the last ``*`` and the text index to
    retry from, so it is O(len(pattern) * len(text)) with no backtracking explosion.
    """
    p = t = 0
    star = mark = -1
    while t < len(text):
        if p < len(pattern) and pattern[p] == "*":
            star, mark = p, t
            p += 1
        elif p < len(pattern) and pattern[p] == text[t]:
            p += 1
            t += 1
        elif star >= 0:
            mark += 1
            p, t = star + 1, mark
        else:
            return False
    while p < len(pattern) and pattern[p] == "*":
        p += 1
    return p == len(pattern)


def glob_matches(glob: str, path: str) -> bool:
    """NF-2026-02698: does the repo-relative ``path`` fall under the root ``glob``?

    Segment-aware (``/``-separated): ``*`` matches within one path segment, never across
    ``/``; a mid-path whole-segment ``**`` matches any number of directories (none
    included), and a trailing ``**`` any path beneath (at least one character). Neither
    ``fnmatch`` (its ``*`` crosses ``/``) nor a regex is used: a walk over (glob segment,
    path segment) pairs is O(glob segments * path segments * segment work) whatever the
    wildcards, where a compiled pattern backtracks exponentially on a hostile glob.
    """
    from .accept_neighbour_tests import _segment_matches

    globs, parts = glob.split("/"), path.split("/")
    reach = [False] * (len(parts) + 1)  # reach[i]: the globs so far consumed parts[:i]
    reach[0] = True
    last = len(globs) - 1
    for index, segment in enumerate(globs):
        if segment == "**":
            if index == last:
                return any(
                    reach[i] and "/".join(parts[i:]) != "" for i in range(len(parts))
                )
            spread, carry = [False] * len(reach), False
            for i in range(len(reach)):
                carry = reach[i] or (carry and parts[i - 1] != "")
                spread[i] = carry
            reach = spread
            continue
        step = [False] * len(reach)
        for i in range(len(parts)):
            step[i + 1] = reach[i] and _segment_matches(segment, parts[i])
        reach = step
    return reach[len(parts)]


def _under_any_root(path: str, roots: Iterable[str]) -> bool:
    from .accept_neighbour_tests import glob_matches

    return any(glob_matches(root, path) for root in roots)


# A declared rule's bounds: every field is data, so each is capped and refused over the cap.
MAX_DECLARED_TIER_RULES = 16
MAX_DECLARED_ROOTS = 8
MAX_DECLARED_TESTS = 16
MAX_ROOT_GLOB_CHARS = 200
_TIER_RULE_NAME = re.compile(r"[a-z][a-z0-9_]{0,47}")
_TIER_RULE_KEYS = frozenset({"rule", "roots", "tests"})
_GLOB_SEGMENT = re.compile(r"[A-Za-z0-9_.+@-]*(?:\*[A-Za-z0-9_.+@-]*)*")


def _valid_root_glob(glob: Any) -> bool:
    from .accept_neighbour_tests import _GLOB_SEGMENT, MAX_ROOT_GLOB_CHARS

    if not isinstance(glob, str) or not 0 < len(glob) <= MAX_ROOT_GLOB_CHARS:
        return False
    for segment in glob.split("/"):
        if segment == "**":
            continue
        if not segment or segment in (".", "..") or "**" in segment:
            return False
        if not _GLOB_SEGMENT.fullmatch(segment):
            return False
    return True


def _valid_declared_test(test: Any) -> bool:
    from .accept_neighbour_tests import _COLLECTED_TEST_PATH, _TEST_PATH

    return (
        isinstance(test, str)
        and _TEST_PATH.fullmatch(test) is not None
        and _COLLECTED_TEST_PATH.fullmatch(test) is not None
        and not {"", ".", ".."} & set(test.split("/"))
    )


def validate_declared_tier_rules(value: Any) -> list[dict[str, Any]]:
    """NF-2026-02698: a repository's declared ``tree_inventory`` rules, or a named refusal.

    ``value`` is a list of ``{"rule": name, "roots": [glob, ...], "tests": [test file, ...]}``.
    A declaration is never repaired or partly accepted: an unknown key (a ``commands``
    field no runner would execute included), a name colliding with a static rule or
    another declaration, an absolute, ``..``, backslash or malformed root glob, a test
    that is not a collected pytest file, an empty list or a count over its cap raises
    :class:`TierRuleError` naming the cause.
    """
    from .accept_neighbour_tests import (
        _TIER_RULE_KEYS,
        _TIER_RULE_NAME,
        CONTRACT_TIER_RULES,
        MAX_DECLARED_ROOTS,
        MAX_DECLARED_TESTS,
        MAX_DECLARED_TIER_RULES,
        TierRuleError,
        _valid_declared_test,
        _valid_root_glob,
    )

    if not isinstance(value, list):
        raise TierRuleError("contract_tier_rules_must_be_list")
    if len(value) > MAX_DECLARED_TIER_RULES:
        raise TierRuleError("contract_tier_rules_too_many")
    reserved = {rule.rule for rule in CONTRACT_TIER_RULES}
    seen: set[str] = set()
    rules: list[dict[str, Any]] = []
    for row in value:
        if not isinstance(row, Mapping):
            raise TierRuleError("contract_tier_rule_must_be_object")
        unknown = sorted(str(key) for key in set(row) - _TIER_RULE_KEYS)
        if unknown:
            raise TierRuleError(f"contract_tier_rule_unknown_key:{unknown[0][:40]}")
        name = row.get("rule")
        if not isinstance(name, str) or not _TIER_RULE_NAME.fullmatch(name):
            raise TierRuleError("contract_tier_rule_name_invalid")
        if name in reserved:
            raise TierRuleError(f"contract_tier_rule_name_reserved:{name}")
        if name in seen:
            raise TierRuleError(f"contract_tier_rule_name_duplicate:{name}")
        seen.add(name)
        roots, tests = row.get("roots"), row.get("tests")
        if not isinstance(roots, list) or not 0 < len(roots) <= MAX_DECLARED_ROOTS:
            raise TierRuleError(f"contract_tier_rule_roots_invalid:{name}")
        if not all(_valid_root_glob(root) for root in roots):
            raise TierRuleError(f"contract_tier_rule_root_glob_invalid:{name}")
        if not isinstance(tests, list) or not 0 < len(tests) <= MAX_DECLARED_TESTS:
            raise TierRuleError(f"contract_tier_rule_tests_invalid:{name}")
        if not all(_valid_declared_test(test) for test in tests):
            raise TierRuleError(f"contract_tier_rule_test_invalid:{name}")
        rules.append(
            {"rule": name, "roots": list(dict.fromkeys(roots)), "tests": list(dict.fromkeys(tests))}
        )
    return rules


def declared_tier_rules(repo_root: Path | str) -> tuple[ContractTierRule, ...]:
    """NF-2026-02698: the rules ``repo_root``'s repository policy declares, in policy order.

    Read from the canonical root (never a candidate tree, so a candidate cannot edit
    its own gate). A malformed policy raises ``RepoPolicyError``; nothing is skipped.
    """
    from . import repo_policy  # lazy: repo_policy validates through this module
    from .accept_neighbour_tests import TIER_TRIGGER_TREE_INVENTORY, ContractTierRule

    section = repo_policy.load_policy(repo_root).get("accept", {})
    return tuple(
        ContractTierRule(
            row["rule"], TIER_TRIGGER_TREE_INVENTORY, tuple(row["roots"]), tuple(row["tests"])
        )
        for row in section.get("contract_tier_rules", ())
    )


def _with_referencing(
    root: Path,
    selection: NeighbourSelection,
    changed_paths: Iterable[Any],
    declared_commands: Sequence[str],
    candidate_root: Path | str | None = None,
) -> NeighbourSelection:
    """Add the tests that load a changed module by path or ratchet its size.

    Ratchet tests first, then path order, at most ``MAX_REFERENCING_TESTS``;
    tests the declared validation names, the selection holds or
    ``INVARIANT_TESTS`` lists are left out. NF-2026-02298: a changed non-Python path
    also selects the tests whose text names its repo-relative path (rank 2) or a
    distinctive basename (rank 3), after the stem ranks.

    NF-2026-02777: a collected test the declared validation does not name that binds a
    changed ``src/`` module's ``<STEM>_MAX_LINES`` ratchet (:func:`_structural_pin`) is
    pinned: recorded in ``structural_reference`` with its reason even when another tier
    already holds it, kept past ``MAX_REFERENCING_TESTS``, and added here when no tier
    holds it. NF-2026-02881: so is one reading the changed module's source through its
    quoted path segments (``SRC / "aiworkhub" / "x.py"``, ``source_path_read``). A test
    that only names the module's path or file name is ranked and capped as before.
    """
    from .accept_neighbour_tests import (
        INVARIANT_TESTS,
        MAX_REFERENCING_TESTS,
        _added_importer_stems,
        _advice,
        _collected_tests,
        _distinctive_basename,
        _non_python_paths,
        _path_segment_pattern,
        _production_paths,
        _read_test,
        _referencing_rank,
        _scan_workers,
        _stem_patterns,
        _structural_pin,
        _structural_pin_patterns,
    )

    if selection.limit == 0:
        return selection
    production = _production_paths(changed_paths)
    stems = sorted(
        (
            {path.rsplit("/", 1)[-1][: -len(".py")] for path in production}
            | _added_importer_stems(root, candidate_root, changed_paths)
        )
        - {"__init__"}  # a package's __init__.py is named by fixtures that build packages
    )
    extra = _non_python_paths(changed_paths)
    if extra:  # the receipt shows why these tests ran
        named_paths = tuple(dict.fromkeys((*selection.production_paths, *extra)))
        selection = replace(selection, production_paths=named_paths)
    basenames = sorted({name for name in map(_distinctive_basename, extra) if name})
    # NF-2026-02839: ROOT / 'data' / 'x.json' names data/x.json at the full-path rank,
    # whatever the basename's length; the basename is only the substring prefilter here.
    segments = [
        (path.rsplit("/", 1)[-1], re.compile(source))
        for path in extra
        if (source := _path_segment_pattern(path)) is not None
    ]
    if not stems and not extra and not production:
        return selection
    from .accept_neighbour_tests import _pytest_whole_files

    named = _pytest_whole_files(declared_commands)
    present = set(selection.tests)
    # NF-2026-02777: held and invariant tests are scanned too, for pins only.
    scanned = [
        (test, path) for test, path in _collected_tests(root) if not _advice._covers(named, test)
    ]
    literal, ratchet = _stem_patterns(stems) if stems else (None, None)
    pin_patterns = _structural_pin_patterns(production)
    needles = (
        tuple(f"{stem}.py" for stem in stems)
        + tuple(f"{stem.upper()}_MAX_LINES" for stem in stems)
        + tuple(extra)
        + tuple(basenames)
        + tuple(name for name, _pattern in segments)
    )

    def rank(text: str) -> int | None:
        # Either pattern needs one of these substrings; ``in`` is far cheaper than a regex.
        if not any(needle in text for needle in needles):
            return None
        found = _referencing_rank(text, literal, ratchet) if literal and ratchet else None
        if found is not None:
            return found
        if any(path in text for path in extra):
            return 2
        if any(name in text and pattern.search(text) for name, pattern in segments):
            return 2
        return 3 if any(name in text for name in basenames) else None

    def scan(item: tuple[str, Path]) -> tuple[int | None, tuple[str, str] | None]:
        text = _read_test(item[1])
        pin = _structural_pin(text, pin_patterns)
        if item[0] in present or item[0] in INVARIANT_TESTS:
            return None, pin
        return rank(text), pin

    # Measured 2026-11-02 over the canonical tests/ tree (844 files, 17 MB), three stems:
    # sequential 1.4-2.6 s, 12 threads 0.75-1.1 s, identical ranks. Without the substring
    # filter the GIL-bound regexes dominated (3.4-3.8 s) and threads gained little.
    # pool.map keeps candidate order, so the result equals a sequential scan.
    with ThreadPoolExecutor(max_workers=_scan_workers(len(scanned))) as pool:
        results = list(pool.map(scan, scanned))
    ranked = sorted(
        (found, test) for (found, _pin), (test, _path) in zip(results, scanned)
        if found is not None
    )
    pins = {test: pin for (_found, pin), (test, _path) in zip(results, scanned) if pin}
    ordered = tuple(test for _rank, test in ranked)
    if pins:
        selection = replace(
            selection,
            structural_reference=tuple(pins),
            structural_reference_reasons=tuple(
                {"test": test, "reason": reason, "path": path}
                for test, (reason, path) in pins.items()
            ),
        )
    # A pin no tier holds and the ranking skipped (an INVARIANT_TESTS file) is added too.
    unplaced = tuple(test for test in pins if test not in present and test not in ordered)
    if not ordered and not unplaced:
        return selection
    capped = ordered[:MAX_REFERENCING_TESTS]
    kept = capped + tuple(test for test in ordered[MAX_REFERENCING_TESTS:] if test in pins)
    return replace(
        selection,
        tests=selection.tests + kept + unplaced,
        referencing=kept + unplaced,
        referencing_omitted=len(ordered) - len(kept),
    )


def _direct_importers(
    root: Path,
    changed_paths: Iterable[Any],
    declared_commands: Sequence[str],
    limit: int,
    *,
    pinned: frozenset[str] = frozenset(),
) -> tuple[tuple[str, ...], int, str]:
    """NF-2026-02390: ``(direct, omitted, reason)`` for the changed ``src/`` modules.

    Every collected test that imports a changed module (see
    :mod:`aiworkhub.accept_neighbour_direct`), minus the tests the declared
    validation names and ``INVARIANT_TESTS``: all of them while they fit
    ``DIRECT_IMPORTER_CAP``, in path order. On overflow they are first ordered by
    testmap score (:func:`_overflow_order`), so the cut drops the least-related
    importers. When the scores cannot be read, path order decides and the reason
    says ``unranked``.

    NF-2026-02971: the cap is per changed module. On overflow, a module with more
    importers than the cap is a hub, and only the files binding nothing but hubs are
    cut. The importers of every other changed module are kept, so a hub in the same
    change never pushes them out (``:non_hub_kept=N`` in the reason).

    NF-2026-02976: so is every importer in ``pinned`` -- the selection's pinned structural
    references, a changed module's ratchet tests -- however low the testmap ranks it.
    """
    from .accept_neighbour_tests import (
        INVARIANT_TESTS,
        _advice,
        _collected_tests,
        _direct,
        _overflow_order,
        _production_paths,
        _scan_workers,
        _testmap_scores,
    )

    if limit == 0:
        return (), 0, ""
    production = _production_paths(changed_paths)
    modules = _direct.changed_modules(production)
    if not modules:
        return (), 0, ""
    from .accept_neighbour_tests import _pytest_whole_files

    named = _pytest_whole_files(declared_commands)
    candidates = [
        (test, path)
        for test, path in _collected_tests(root, bounded=False)
        if test not in INVARIANT_TESTS and not _advice._covers(named, test)
    ]
    bindings = _direct.scan_direct_bindings(
        candidates, modules, workers=_scan_workers(len(candidates))
    )
    if not bindings:
        return (), 0, ""
    found = tuple(test for test, _bound in bindings)
    if len(found) <= _direct.DIRECT_IMPORTER_CAP:
        return _direct.cap_direct(found)
    scores, why, _complete = _testmap_scores(root, production, named)
    ranked, unranked = _overflow_order(found, scores, why)
    # NF-2026-02971: the overflow is a hub's; the importers of every other changed module
    # stay outside the cap.
    protected = _direct.non_hub_importers(bindings)
    # NF-2026-02976: a pinned ratchet test of a changed module stays outside the cap too.
    protected = protected.union(test for test in found if test in pinned)
    kept, omitted, reason = _direct.cap_direct(ranked, protected)
    return kept, omitted, reason + unranked


# NF-2026-02695: eaec5f77 was accepted while tests/test_worker_workspace.py had 16
# failures -- the structural lane's cap ranked the changed module's own test file out
# and no later tier added it. Each changed module's primary test file now runs last,
# outside ``limit``, unless a declared run or an existing entry already covers it.
PRIMARY_TEST_PREFIX = "primary_test"


def _with_primary_tests(
    root: Path,
    selection: NeighbourSelection,
    changed_paths: Iterable[Any],
    declared_commands: Sequence[str],
) -> NeighbourSelection:
    """NF-2026-02695: append each changed module's primary test file nothing covers.

    A primary test file present under ``root`` is appended whole, outside ``limit``,
    unless a declared pytest run collects it whole (``_pytest_whole_files``: a narrowed
    or node-id run never excuses it) or an entry already holds it, as the file or as a
    node id of it. Strictly additive: no entry is removed, folded or reordered, so a
    selection that already holds the file runs as before.
    """
    from .accept_neighbour_tests import (
        _COLLECTED_TEST_PATH,
        _TEST_PATH,
        PRIMARY_TEST_PREFIX,
        _advice,
        _primary_test_path,
        _production_paths,
        _pytest_whole_files,
    )

    if selection.limit == 0:
        return selection
    owners: dict[str, list[str]] = {}
    for path in _production_paths(changed_paths):
        test = _primary_test_path(path)
        if _TEST_PATH.fullmatch(test) and _COLLECTED_TEST_PATH.fullmatch(test):
            owners.setdefault(test, []).append(path)
    if not owners:
        return selection
    whole = _pytest_whole_files(declared_commands)
    held = [entry.split("::", 1)[0] for entry in selection.tests]
    added = tuple(
        test
        for test in owners
        if not _advice._covers(held, test)
        and not _advice._covers(whole, test)
        and (root / test).is_file()
    )
    if not added:
        return selection
    modules = sorted({posixpath.basename(path) for test in added for path in owners[test]})
    return replace(
        selection,
        tests=selection.tests + added,
        primary_test=added,
        primary_test_reason=f"{PRIMARY_TEST_PREFIX}:" + ",".join(modules),
    )
