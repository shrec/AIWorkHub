"""Neighbour-test selection: lanes, tiers, contract tier and dev budget (NF-2026-02787).

Phase 1 of the ``accept_neighbour_tests`` split: the code that decides WHICH
neighbour tests run -- :func:`select_neighbour_tests` and its impact-map and
structural lanes, the contract-gate pin, the contract tier with its static table,
the repository-declared tier rules and their glob matching, the referencing,
reach, direct-importer and primary-test tiers, and the development budget's cut.
Behaviour is unchanged: every body below was moved verbatim from
:mod:`aiworkhub.accept_neighbour_tests`.

:mod:`aiworkhub.accept_neighbour_tests` stays the public facade and re-exports
every name defined here, so no caller changes.

Name-resolution rule (shared with :mod:`aiworkhub.neighbour_runner` and
:mod:`aiworkhub.neighbour_evidence`): the facade is the one patch surface. A
moved body binds every neighbour-lane name it reads -- a function, class or
constant of the facade or of a split module, this module included, and the
facade's module aliases (``_advice``, ``_impact``, ``_direct``) -- with one
function-local ``from .accept_neighbour_tests import ...`` executed at call time,
so ``monkeypatch.setattr(accept_neighbour_tests, "_select", ...)`` (or
``_impact_lane``, ``CONTRACT_TIER_RULES``, ``DEV_NEIGHBOUR_BUDGET_FILES``, ...)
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
# nothing. What the budget cuts is ``deferred_tests``, run by the post-accept sweep. A
# fixed constant, deliberately not a setting; the release cut still runs the full suite.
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
)
# NF-2026-01947: a test that loads a changed module by path ("<stem>.py") has no
# testmap import edge, and a NAME_MAX_LINES ratchet on a module with many related
# tests can rank below the neighbour cap. Both run whenever their module changed,
# outside the neighbour cap and under their own ceiling.
MAX_REFERENCING_TESTS = 12
REFERENCING_SCAN_MAX_BYTES = 1024 * 1024
# The ``referencing_reason`` prefix of a failed scan; the dev budget then cuts nothing.
REFERENCING_SCAN_FAILED = "referencing_scan_failed"
# Neighbour refactor Phase 1.2: the impact lane's mark for paths the map lacks, and the
# reach/direct reason when the fresh map decides for every changed path instead.
_UNMAPPED_MARK = ";structural_for_unmapped:"
MAP_DECIDES_REASON = "impact_map_decides"
# NF-2026-02220: the lane that decided the ranked part of a selection -- the recorded
# test-impact map when it is fresh for every changed path, else the structural lane.
LANE_IMPACT_MAP = "impact_map"
LANE_STRUCTURAL = "structural"
# The impact lane is uncapped (never narrower than the selector), so its one argv must
# stay under the 32767-character Windows command line; node ids fold to files first.
MAX_IMPACT_COMMAND_CHARS = 24_000


@dataclass(frozen=True)
class NeighbourSelection:
    """The ranked neighbour tests for one candidate, or why there are none."""

    tests: tuple[str, ...]
    reason: str
    limit: int
    production_paths: tuple[str, ...] = ()
    related_count: int = 0
    unavailable_paths: tuple[Mapping[str, str], ...] = field(default=())
    invariant: tuple[str, ...] = ()
    referencing: tuple[str, ...] = ()
    referencing_omitted: int = 0
    referencing_reason: str = ""
    # NF-2026-02102: "node" or "file_fallback"; empty when no candidate_root was given.
    selection_mode: str = ""
    node_count: int = 0
    fallback_reasons: tuple[Mapping[str, str], ...] = field(default=())
    # NF-2026-02162: the pinned MCP contract gate and why it was added.
    contract_gate: tuple[str, ...] = ()
    contract_gate_reason: str = ""
    # NF-2026-02220: LANE_IMPACT_MAP or LANE_STRUCTURAL, and why that lane decided.
    lane: str = ""
    lane_reason: str = ""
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
    # NF-2026-01130: the entries the reach tier appended (a test reaching a changed
    # name through a re-exporting module or a fake) -- node ids where every site lies
    # in a test node (NF-2026-02540), whole files otherwise -- the files whose node ids
    # it folded, how many whole files REACH_CAP left out, and why.
    reach: tuple[str, ...] = ()
    reach_folded: tuple[str, ...] = ()
    reach_omitted: int = 0
    reach_reason: str = ""
    # NF-2026-02695: the changed modules' primary test files appended last, outside
    # ``limit``, because no declared run or entry covered them; why, or why it failed.
    primary_test: tuple[str, ...] = ()
    primary_test_reason: str = ""
    # The collected test files the candidate added or changed: a run that only skips
    # them records them as ``unexecuted``. Bookkeeping, not part of the selection.
    changed_tests: tuple[str, ...] = field(default=(), compare=False)
    # NF-2026-02734: the entries DEV_NEIGHBOUR_BUDGET_FILES cut (sorted, exact ids; the
    # post-accept sweep runs them), the budget applied, the files the kept entries cost,
    # and why the budget could not be applied (the selection then runs uncut). The tier
    # tuples above keep recording what each tier selected, deferred entries included.
    deferred_tests: tuple[str, ...] = ()
    budget_files: int = field(default=0, compare=False)
    budget_used_files: int = field(default=0, compare=False)
    budget_reason: str = field(default="", compare=False)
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
            - len(self.reach)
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
        if self.reach or self.reach_omitted:
            record["reach"] = list(self.reach)
            record["reach_folded"] = list(self.reach_folded)
            record["reach_omitted"] = self.reach_omitted
        if self.reach_reason:
            record["reach_reason"] = self.reach_reason
        if self.primary_test:
            record["primary_test"] = list(self.primary_test)
        if self.primary_test_reason:
            record["primary_test_reason"] = self.primary_test_reason
        if self.reason:
            record["reason"] = self.reason
        if self.unavailable_paths:
            record["unavailable_paths"] = [dict(row) for row in self.unavailable_paths]
        if self.selection_mode:
            record["selection_mode"] = self.selection_mode
            record["node_level"] = self.selection_mode == "node"
            record["node_count"] = self.node_count
            record["fallback_reasons"] = [dict(row) for row in self.fallback_reasons]
        if self.lane:
            record["lane"] = self.lane
            record["lane_reason"] = self.lane_reason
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
    """Rank the related tests of ``changed_paths`` that ``declared_commands`` miss.

    NF-2026-02220: when the recorded test-impact map is fresh for every changed
    path, the selector's tests decide (``lane="impact_map"``), uncapped, so the
    run is never narrower than that result together with the declared runs.
    Otherwise -- or when the impact lane raises -- the structural lane below
    decides unchanged (``lane="structural"``) and ``lane_reason`` names why.

    Structural: highest testmap score first, ties by path, capped at ``limit`` (at most
    ``MAX_NEIGHBOUR_TESTS``). Only test files present under ``repo_root`` are
    kept. With ``candidate_root`` the impacted test nodes replace those files
    when every changed path maps to nodes (NF-2026-02102). ``INVARIANT_TESTS``
    and the tests that load a changed module by path or ratchet its size
    follow, outside that cap; only the ratchet tests are pinned past every later
    cap, budget and reuse (NF-2026-02777, ``structural_reference``). Never raises.

    NF-2026-02390: in either lane the tests that directly import a changed
    module (``direct``) are added last, outside ``limit`` under ``DIRECT_IMPORTER_CAP``
    with any overflow in ``direct_omitted``/``direct_reason``. The tier is strictly
    additive: every entry above stays as it was, node ids included, and only the
    importers no entry already covers are appended.

    NF-2026-02540: both tiers cut by relevance, not count. The reach tier appends
    node ids where its sites lie inside test nodes; with every changed name known
    the direct tier keeps only testmap-related importers (``direct_unrelated``).

    NF-2026-02695: in either lane each changed module's primary test file
    (``tests/test_<stem>.py``) present under ``repo_root`` is appended whole after
    every other tier, outside ``limit``, unless a declared run or an entry already
    covers it (``primary_test``/``primary_test_reason``).

    NF-2026-02734: the composed selection is then cut to
    :data:`DEV_NEIGHBOUR_BUDGET_FILES` files over the SUM of every tier above
    (:func:`_with_dev_budget`); no tier is removed, and the cut entries are named in
    ``deferred_tests`` for the post-accept sweep. Under budget ``tests`` is unchanged.
    """
    from .accept_neighbour_tests import (
        _UNMAPPED_MARK,
        CONTRACT_TIER_PREFIX,
        LANE_STRUCTURAL,
        MAP_DECIDES_REASON,
        PRIMARY_TEST_PREFIX,
        REFERENCING_SCAN_FAILED,
        _bounded_limit,
        _changed_names,
        _changed_tests,
        _direct_importers,
        _empty,
        _impact_lane,
        _production_paths,
        _select,
        _with_contract_gates,
        _with_contract_tier,
        _with_dev_budget,
        _with_direct,
        _with_invariants,
        _with_primary_tests,
        _with_reach,
        _with_referencing,
    )

    bounded = _bounded_limit(limit)
    if (Path(repo_root) / NEIGHBOUR_TESTS_OFF).is_file():
        return _empty(NEIGHBOUR_TESTS_OFF_REASON, bounded)
    try:
        changed_paths = tuple(changed_paths)
    except Exception:  # an unreadable path list selects through no lane, never raises
        changed_paths = ()
    try:
        impact, why = _impact_lane(
            Path(repo_root), changed_paths, declared_commands, bounded, candidate_root
        )
    except Exception as exc:  # an unknown map never narrows: the structural lane decides
        impact, why = None, f"impact_map_failed:{type(exc).__name__}"
    if impact is not None:
        selection = impact
    else:
        try:
            selection = _select(
                Path(repo_root), changed_paths, declared_commands, bounded, candidate_root
            )
        except Exception as exc:  # the lane is evidence-gathering: it records, never raises
            selection = _empty(f"neighbour_selection_failed:{type(exc).__name__}", bounded)
        selection = replace(selection, lane=LANE_STRUCTURAL, lane_reason=why)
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
    # Neighbour refactor Phase 1.2: when the fresh map decides for every changed path,
    # its selection already holds each recorded test node that executed the change, the
    # importers and name sites among them, so the reach and direct scans would only re-add
    # them at full cost. A path the map lacks (structural_for_unmapped) keeps both tiers.
    map_decides = impact is not None and _UNMAPPED_MARK not in impact.lane_reason
    changed: tuple[frozenset[str], tuple[str, ...]] | None = None
    if candidate_root is not None and not map_decides:
        try:  # NF-2026-02540: one changed-name diff shared by the reach and direct tiers
            changed = _changed_names(
                Path(repo_root), _production_paths(changed_paths), candidate_root
            )
        except Exception:  # each tier recomputes it and names its own failure
            changed = None
    reach_ok = True
    if map_decides:
        selection = replace(
            selection, reach_reason=MAP_DECIDES_REASON, direct_reason=MAP_DECIDES_REASON
        )
    else:
        try:
            selection = _with_reach(
                Path(repo_root), selection, changed_paths, declared_commands, candidate_root,
                changed=changed,
            )
        except Exception as exc:  # NF-2026-01130: a failed reach scan is named, never silent
            reach_ok = False
            reason = f"reach_scan_failed:{type(exc).__name__}"
            selection = replace(selection, reach_reason=reason)
    selection = replace(selection, changed_tests=_changed_tests(changed_paths))
    try:
        # NF-2026-02540: the direct tier trusts the reach tier for importers naming a
        # change; when that scan failed or its cap omitted files it gets no candidate
        # tree and fails closed. NF-2026-02976: a pinned structural reference (a ratchet
        # test of a changed module) is never cut by the hub cap.
        if not map_decides:
            direct, direct_omitted, direct_reason = _direct_importers(
                Path(repo_root), changed_paths, declared_commands, bounded,
                candidate_root if reach_ok and not selection.reach_omitted else None,
                changed=changed,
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
    selection = _with_dev_budget(selection, changed_paths, declared_commands)
    if candidate_root is None:
        return selection
    # NF-2026-02951: LAST, after every tier and the budget. The run executes inside
    # ``candidate_root``; a test file canonical gained after the snapshot was sealed is
    # absent there and pytest would exit 4 on it, so it is dropped and named.
    try:
        root = Path(candidate_root)
        kept: list[str] = []
        absent: list[str] = []
        for entry in selection.tests:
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
# it fills beside reach/direct. Every entry no tier claims is the ranked lane's.
_BUDGET_TIER_CHANGED = 0  # candidate-changed tests, each changed module's primary test
_BUDGET_TIER_REACH = 1  # reach, direct importers, referencing
_BUDGET_TIER_INVARIANT = 2  # INVARIANT_TESTS, contract gate, contract tier
_BUDGET_TIER_RANKED = 3  # the impact-map or structural ranking


def _apply_dev_budget(
    selection: NeighbourSelection,
    changed_paths: Iterable[Any],
    declared_commands: Sequence[str],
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

    budget = DEV_NEIGHBOUR_BUDGET_FILES
    first_tier: dict[str, int] = {}

    def claim(entries: Iterable[str], tier: int) -> None:
        for entry in entries:
            file = _entry_file(str(entry))
            first_tier[file] = min(first_tier.get(file, tier), tier)

    primaries = [_primary_test_path(path) for path in _production_paths(changed_paths)]
    claim((*_changed_tests(changed_paths), *primaries, *selection.primary_test),
          _BUDGET_TIER_CHANGED)
    claim((*selection.reach, *selection.direct, *selection.referencing), _BUDGET_TIER_REACH)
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
    ranked = sorted(
        order, key=lambda file: (first_tier.get(file, _BUDGET_TIER_RANKED), order[file])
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
        budget_files=budget, budget_used_files=used,
    )


def _impact_lane(
    root: Path,
    changed_paths: Sequence[Any],
    declared_commands: Sequence[str],
    limit: int,
    candidate_root: Path | str | None,
) -> tuple[NeighbourSelection | None, str]:
    """NF-2026-02220: the test-impact selector's tests, or ``(None, reason)``.

    The map under ``root`` must record every changed path with the content
    ``root`` holds now; a test module ``root`` lacks counts as recorded, since the
    selector always selects a new test whole. ``candidate_root`` must hold every
    file the map records and every collected test of ``root``, and the selector's
    diff of ``candidate_root`` against its ``HEAD`` must show every changed path.
    Any miss, a full-suite answer or an unrunnable selected test is the named
    reason, and the caller decides through the structural lane instead.

    NF-2026-02542: when the map carries ``recorded_head`` and the candidate's ``HEAD``
    descends from it, the selector diffs the candidate against that commit instead, over
    every path: a changed path or recorded dependency whose content moved since
    recording is then part of the change set, not a stale refusal.
    """
    from .accept_neighbour_tests import (
        _UNMAPPED_FALLBACK_ANSWERED,
        _UNMAPPED_MARK,
        LANE_IMPACT_MAP,
        NeighbourSelection,
        _absorbed,
        _advice,
        _CandidatePresence,
        _collected_tests,
        _impact,
        _impact_tests,
        _map_state,
        _non_python_paths,
        _production_paths,
        _select,
    )

    if limit == 0:
        return None, "impact_map_skipped:neighbour_limit_zero"
    production = _production_paths(changed_paths)
    non_python = _non_python_paths(changed_paths)  # NF-2026-02298: selector paths too
    if not production and not non_python:
        return None, "impact_map_skipped:no_changed_production_python"
    map_path = _impact.map_directory(root) / _impact.MAP_FILE_NAME
    payload, problem = _impact.load_map(map_path)
    digests = payload.get("digests") if payload is not None else None
    if not isinstance(digests, Mapping):
        return None, f"impact_map_unavailable:{problem or 'map_schema_mismatch'}"
    changed = sorted({path for path in map(_advice._normalize_path, changed_paths) if path})
    # NF-2026-02542: a map recorded at a commit (recorded_head) the candidate's HEAD
    # descends from is selected from that commit, so every change since recording is in
    # the selector's diff: a path whose content moved since then is no refusal. Without
    # the key, or not an ancestor, or on a git error, ``since`` is None: as before.
    head = _impact.recorded_head(payload or {})
    since = (
        head
        if head is not None
        and candidate_root is not None
        and _impact.is_ancestor(Path(candidate_root), head)
        else None
    )
    # NF-2026-02619: a changed path the map does not record as ``root`` holds it now
    # (digest-keyed) falls back on its own: the structural lane selects for it alone and
    # the selector decides for the rest. The whole lane falls back when no changed path
    # maps, or when an unmapped one reconfigures every test (a global invalidator the
    # selector would answer with the full suite, had it been shown the path).
    unmapped = {
        path: state
        for path in changed
        if (state := _map_state(root, digests, path)) and not (since and state == "stale")
    }
    mapped = [path for path in changed if path not in unmapped]
    invalidating = [path for path in unmapped if _impact.is_global_invalidator(path)]
    if invalidating or not mapped:
        first = (invalidating or changed)[0]
        return None, f"impact_map_{unmapped[first]}:{first}"
    if candidate_root is None:
        return None, "impact_map_skipped:no_candidate_tree"
    candidate = Path(candidate_root)
    # NF-2026-02662: a sparse worker worktree holds only part of the tree; a path its
    # index marks skip-worktree, or does not track at all, does not make it incomplete.
    presence = _CandidatePresence(candidate)
    collected = [test for test, _path in _collected_tests(root, bounded=False)]
    present = sorted(set(digests) | set(collected))
    for path in present:
        if (
            path not in changed
            and (root / path).is_file()
            and not presence.holds(path, untracked_ok=True)
        ):
            return None, f"impact_map_candidate_tree_incomplete:{path}"
    # Fail open: a collected test the map lacks, or records with other content than
    # ``root`` holds now, is not fresh, so it runs whole whatever the selector says.
    kept = {
        test: ("impact_map_not_fresh_for_test",)
        for test in collected
        if test not in changed and _map_state(root, digests, test)
    }
    # NF-2026-02707: any other recorded path (a test helper, an unchanged production
    # module) whose content moved since recording joins the change set: the selector runs
    # whole every test whose row references it, and selection goes on for the rest. A
    # moved global invalidator (conftest.py, pytest.ini) reconfigures every test, so the
    # structural lane decides. With the diff from the recorded head (NF-2026-02542) every
    # such move is in the diff already and goes through the selector's rules.
    moved: list[str] = []
    if since is None:
        moved = [
            path
            for path in sorted(set(digests) - set(changed) - set(collected))
            if _map_state(root, digests, path)
        ]
        invalidating = [path for path in moved if _impact.is_global_invalidator(path)]
        if invalidating:
            return None, f"impact_map_stale_dependency:{invalidating[0]}"
    result = _impact.select_tests(
        candidate, since or "HEAD", paths=() if since else mapped, map_path=map_path,
        moved=tuple(moved),
    )
    if result.full_suite_required:
        return None, "impact_map_full_suite:" + ";".join(result.full_suite_reasons)
    # Only the real changed paths must be in the diff; a moved path never is.
    unseen = [path for path in mapped if path not in result.changed_paths]
    if unseen:
        return None, f"impact_map_diff_missing:{unseen[0]}"
    tests, problem = _impact_tests(
        candidate, {**result.selected, **kept}, declared_commands,
        presence=presence, changed=changed,
    )
    if problem:
        return None, problem
    lane_reason = f"impact_map_fresh:{len(mapped)}"
    if moved:
        lane_reason += f":moved_dependencies:{len(moved)}"
    if since is not None:
        lane_reason = (
            f"impact_map_since_recorded_head:{len(mapped)}:changes_since_recording:"
            f"{len(result.changed_paths)}"
        )
    if kept:
        lane_reason += f";map_stale_tests_kept:{len(kept)}"
    unavailable: tuple[Any, ...] = ()
    if unmapped:
        fallback = _select(root, tuple(unmapped), declared_commands, limit, candidate_root)
        first = next(iter(unmapped))
        # Fail closed: a structural answer that is not one (testmap or freshness refused)
        # sends the whole lane structural, exactly as before NF-2026-02619.
        if fallback.reason not in _UNMAPPED_FALLBACK_ANSWERED:
            return None, f"impact_map_{unmapped[first]}:{first}"
        unavailable = tuple(fallback.unavailable_paths)
        tests = _absorbed([*tests, *fallback.tests])
        lane_reason += (
            f"{_UNMAPPED_MARK}{len(unmapped)}:impact_map_{unmapped[first]}:{first}"
            f":{len(fallback.tests)}"
        )
    return NeighbourSelection(
        tests=tests, reason="" if tests else "no_impacted_tests", limit=limit,
        production_paths=(*production, *non_python), related_count=len(tests),
        lane=LANE_IMPACT_MAP, lane_reason=lane_reason, unavailable_paths=unavailable,
    ), ""


# NF-2026-02619: the structural reasons that still answer for an unmapped path (a
# selection, or a proven-empty one); any other reason fails the impact lane closed.
_UNMAPPED_FALLBACK_ANSWERED = frozenset(
    {"", "no_related_tests", "no_changed_production_python", "neighbour_limit_zero"}
)


def _with_contract_gates(
    root: Path,
    selection: NeighbourSelection,
    changed_paths: Iterable[Any],
    declared_commands: Sequence[str],
) -> NeighbourSelection:
    """NF-2026-02162: pin the MCP schema-freeze gate when a tool-surface module changed.

    The whole gate file is appended outside the neighbour cap, so the cap never drops
    it and a successful node lane does not hide it. Ranked entries of the gate file
    (file or node ids) fold into the pinned whole file. A gate the declared validation
    already names is not run twice; a gate file missing from ``root`` is named.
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
    named = _advice._command_names(
        command for command in declared_commands if isinstance(command, str)
    )
    if _advice._covers(named, CONTRACT_GATE_TEST):
        return selection
    if not (root / CONTRACT_GATE_TEST).is_file():
        return replace(
            selection, contract_gate_reason=f"contract_gate_missing:{CONTRACT_GATE_TEST}"
        )
    reason = "contract_gate:" + ",".join(path.rsplit("/", 1)[-1] for path in surface)
    kept = tuple(test for test in selection.tests if test.split("::", 1)[0] != CONTRACT_GATE_TEST)
    folded = len(selection.tests) - len(kept)
    node_count = selection.node_count - folded if selection.selection_mode == "node" else 0
    return replace(
        selection,
        tests=kept + (CONTRACT_GATE_TEST,),
        contract_gate=(CONTRACT_GATE_TEST,),
        contract_gate_reason=reason,
        related_count=max(0, selection.related_count - folded),
        node_count=max(0, node_count),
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
    ``INVARIANT_TESTS`` lists are left out. NF-2026-02298: when the impact lane did
    not decide, a changed non-Python path also selects the tests whose text names its
    repo-relative path (rank 2) or a distinctive basename (rank 3), after the stem ranks.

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
        LANE_IMPACT_MAP,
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
    extra = [] if selection.lane == LANE_IMPACT_MAP else _non_python_paths(changed_paths)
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
    named = _advice._command_names(
        command for command in declared_commands if isinstance(command, str)
    )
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


def _with_reach(
    root: Path,
    selection: NeighbourSelection,
    changed_paths: Iterable[Any],
    declared_commands: Sequence[str],
    candidate_root: Path | str | None,
    *,
    changed: tuple[frozenset[str], tuple[str, ...]] | None = None,
) -> NeighbourSelection:
    """NF-2026-01130: run every test that reaches a changed module through a fake.

    See :mod:`aiworkhub.accept_neighbour_direct` for the predicate. The changed names
    (:func:`_changed_names`; ``changed`` is that result when the caller has it) are the
    functions, classes, methods and module-level bindings whose source differs between
    ``root`` and ``candidate_root``; without a candidate tree only a changed module
    reached as an attribute (``server.core``) selects. A reaching file the selection
    holds whole needs nothing. One it holds as node ids keeps them only when every
    site lies inside those very nodes; otherwise no node of it is provably unrelated
    and the node ids fold into the whole file.

    NF-2026-02540: any other reaching file whose sites all lie inside known test
    nodes is appended as those node ids (``file::node``, sorted), uncapped -- relevant
    by construction. A file that binds a changed module itself is appended that way
    only when every changed name is known; with unknown names it stays whole, as the
    direct tier it would otherwise have run under. The remaining files (a site in a
    helper, a fixture, module level, or an unparseable file) are appended whole, at
    most ``REACH_CAP``; on overflow they are ordered by testmap score first
    (:func:`_overflow_order`, ``:unranked:<why>`` when it cannot answer) and the
    overflow is named. ``_with_direct``, which runs after, skips files already
    covered. Declared, invariant and unreadable-name problems follow the other tiers.
    """
    from .accept_neighbour_tests import (
        INVARIANT_TESTS,
        _advice,
        _changed_names,
        _collected_tests,
        _direct,
        _overflow_order,
        _production_paths,
        _scan_workers,
        _testmap_scores,
        _tree_files,
    )

    if selection.limit == 0:
        return selection
    production = _production_paths(changed_paths)
    modules = _direct.changed_modules(production)
    if not modules:
        return selection
    if changed is None:
        changed = _changed_names(root, production, candidate_root)
    names = set(changed[0])
    problems = list(changed[1])
    known = candidate_root is not None and not problems
    packages = sorted({module.split(".", 1)[0] for module in modules})
    sources = [
        item
        for package in packages
        for item in _tree_files(  # unbounded: an oversized re-exporter fails closed when read
            root, f"src/{package}", lambda child: child.endswith(".py"), bounded=False
        )
    ]
    reexporters, module_aliases, name_aliases = _direct.scan_reexporters(
        sources, modules, frozenset(names), workers=_scan_workers(len(sources))
    )
    named = _advice._command_names(
        command for command in declared_commands if isinstance(command, str)
    )
    whole = {test for test in selection.tests if "::" not in test}
    candidates = [
        (test, path)
        for test, path in _collected_tests(root)
        if test not in whole and test not in INVARIANT_TESTS and not _advice._covers(named, test)
    ]
    leaves = frozenset({module.rsplit(".", 1)[-1] for module in modules} | module_aliases)
    hits = _direct.scan_reach(
        candidates, modules, reexporters, leaves, _direct.reach_names(names | name_aliases),
        workers=_scan_workers(len(candidates)),
    )
    held: dict[str, set[str]] = {}
    for test in selection.tests:
        if "::" in test:
            file, node = test.split("::", 1)
            held.setdefault(file, set()).add(node)
    folds: list[str] = []
    file_adds: list[str] = []
    node_adds: list[str] = []
    for hit in hits:
        nodes = held.get(hit.test)
        if nodes is not None:
            if hit.nodes is None or not hit.nodes <= nodes:
                folds.append(hit.test)
        elif hit.nodes is not None and (known or not hit.direct):
            node_adds.extend(f"{hit.test}::{node}" for node in sorted(hit.nodes))
        else:  # NF-2026-01146: a direct-tier file that reaches a change is reached here too
            file_adds.append(hit.test)
    unranked = ""
    if len(file_adds) > _direct.REACH_CAP:
        scores, why, _complete = _testmap_scores(root, production, named)
        file_adds_ranked, unranked = _overflow_order(file_adds, scores, why)
        file_adds = list(file_adds_ranked)
    kept, omitted, cap_reason = _direct.cap_tests(
        file_adds, _direct.REACH_CAP, _direct.REACH_CAP_REASON
    )
    if cap_reason:
        cap_reason += unranked
    # A problem (unreadable/unparseable/unnamed/module-level change) is evidence even
    # when nothing reaches: the replace below records it with ``reach=()``.
    if not folds and not kept and not node_adds and not omitted and not problems:
        return selection
    folded_files = set(folds)
    tests = tuple(test for test in selection.tests if test.split("::", 1)[0] not in folded_files)
    folded = len(selection.tests) - len(tests)
    appended = tuple(sorted(folded_files | set(kept) | set(node_adds)))
    node_count = selection.node_count
    if selection.selection_mode == "node":
        node_count = max(0, node_count - folded)
    return replace(
        selection,
        tests=tests + appended,
        related_count=max(0, selection.related_count - folded),
        node_count=node_count,
        reach=appended,
        reach_folded=tuple(sorted(folded_files)),
        reach_omitted=omitted,
        reach_reason=";".join(reason for reason in (*problems, cap_reason) if reason),
    )


def _direct_importers(
    root: Path,
    changed_paths: Iterable[Any],
    declared_commands: Sequence[str],
    limit: int,
    candidate_root: Path | str | None = None,
    *,
    changed: tuple[frozenset[str], tuple[str, ...]] | None = None,
    pinned: frozenset[str] = frozenset(),
) -> tuple[tuple[str, ...], int, str]:
    """NF-2026-02390: ``(direct, omitted, reason)`` for the changed ``src/`` modules.

    Every collected test that imports a changed module (see
    :mod:`aiworkhub.accept_neighbour_direct`), minus the tests the declared
    validation names and ``INVARIANT_TESTS``.

    NF-2026-02540: when the changed names are known for every changed production
    path (``candidate_root`` given and :func:`_changed_names` named no problem --
    ``changed`` is that result when the caller already has it), an importer that
    names a change is the reach tier's, so only the importers the testmap relates
    to a changed path (score > 0) are kept, highest score first, uncapped, followed by
    any importer the reach tier never scanned (over ``REFERENCING_SCAN_MAX_BYTES``);
    the rest are counted in ``omitted`` with ``direct_unrelated:omitted=N``.

    Fail closed to the NF-2026-02390 tier otherwise -- no ``candidate_root``, any
    changed-name problem, or a testmap that does not answer for every changed
    path: all importers, capped at ``DIRECT_IMPORTER_CAP`` with the overflow
    counted and named. Within the cap the files keep path order; on overflow they
    are first ordered by testmap score (:func:`_overflow_order`), so the cut drops
    the least-related importers. When the scores cannot be read, path order
    decides and the reason says ``unranked``.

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
        _by_score,
        _changed_names,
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
    named = _advice._command_names(
        command for command in declared_commands if isinstance(command, str)
    )
    candidates = [
        (test, path)
        for test, path in _collected_tests(root, bounded=False)
        if test not in INVARIANT_TESTS and not _advice._covers(named, test)
    ]
    found = _direct.scan_direct_importers(
        candidates, modules, workers=_scan_workers(len(candidates))
    )
    if not found:
        return (), 0, ""
    known = False
    if candidate_root is not None:
        try:
            if changed is None:
                changed = _changed_names(root, production, candidate_root)
            known = not changed[1]
        except Exception:  # unknown names: the unfiltered tier decides
            known = False
    if not known and len(found) <= _direct.DIRECT_IMPORTER_CAP:
        return _direct.cap_direct(found)
    scores, why, complete = _testmap_scores(root, production, named)
    if known and complete and scores is not None:
        # The reach tier only lists files within REFERENCING_SCAN_MAX_BYTES: an importer
        # it never saw is not proven unrelated, so it stays (fail closed), after the related.
        offered = {test for test, _path in _collected_tests(root)}
        related = _by_score([test for test in found if scores.get(test, 0.0) > 0], scores)
        unseen = tuple(test for test in found if test not in offered and test not in related)
        # NF-2026-02976: a pinned ratchet importer is never "unrelated": it checks the file.
        held = {*related, *unseen}
        kept = related + unseen + tuple(
            test for test in found if test in pinned and test not in held
        )
        omitted = len(found) - len(kept)
        reason = f"{_direct.DIRECT_UNRELATED_REASON}:omitted={omitted}" if omitted else ""
        return kept, omitted, reason
    if len(found) <= _direct.DIRECT_IMPORTER_CAP:
        return _direct.cap_direct(found)
    ranked, unranked = _overflow_order(found, scores, why)
    # NF-2026-02971: the overflow is a hub's; the importers of every other changed module
    # stay outside the cap. Only the overflowing files are rescanned per module.
    paths = dict(candidates)
    bound = dict(
        _direct.scan_direct_bindings(
            [(test, paths.get(test, root / test)) for test in found],
            modules,
            workers=_scan_workers(len(found)),
        )
    )
    # A found file the rescan no longer binds has no known binding: kept (fail closed).
    protected = _direct.non_hub_importers(
        [(test, bound.get(test, frozenset())) for test in found]
    )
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
    selection that already holds the file -- the impact lane's, say -- runs as before.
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


def _select(
    root: Path,
    changed_paths: Iterable[Any],
    declared_commands: Sequence[str],
    limit: int,
    candidate_root: Path | str | None = None,
) -> NeighbourSelection:
    """The testmap-ranked lane; it never depends on the NF-2026-02390 direct tier."""
    from .accept_neighbour_tests import (
        _COLLECTED_TEST_PATH,
        _TEST_PATH,
        NeighbourSelection,
        _advice,
        _empty,
        _production_paths,
        _testmap_related,
        _with_nodes,
    )

    if limit == 0:
        return _empty("neighbour_limit_zero", limit)
    production = _production_paths(changed_paths)
    if not production:
        return _empty("no_changed_production_python", limit)
    consulted = tuple(production[: _advice.MAX_PRODUCTION_PATHS])
    named = _advice._command_names(
        command for command in declared_commands if isinstance(command, str)
    )
    try:
        freshness = _advice._freshness_states(root, consulted)
    except Exception as exc:  # unresolved repo, missing or unreadable index, ...
        return _empty(_advice._failure_reason(exc), limit, production_paths=consulted)
    freshness, best, unavailable, answered = _testmap_related(root, consulted, named, freshness)
    if not answered:
        reason = unavailable[0]["reason"] if unavailable else "testmap_not_answered"
        return _empty(
            reason, limit, production_paths=consulted, unavailable_paths=tuple(unavailable)
        )
    runnable = {
        test: score
        for test, (score, _path) in best.items()
        if _TEST_PATH.fullmatch(test)
        and _COLLECTED_TEST_PATH.fullmatch(test)
        and (root / test).is_file()
    }
    ranked = sorted(runnable.items(), key=lambda item: (-item[1], item[0]))
    tests = tuple(test for test, _score in ranked[:limit])
    selection = NeighbourSelection(
        tests=tests,
        reason="" if tests else "no_related_tests",
        limit=limit,
        production_paths=consulted,
        related_count=len(ranked),
        unavailable_paths=tuple(unavailable),
    )
    if candidate_root is None:
        return selection
    try:
        return _with_nodes(root, Path(candidate_root), selection, freshness, named)
    except Exception as exc:  # unknown never selects fewer than the file rule
        failed = ({"path": "", "reason": f"node_selection_failed:{type(exc).__name__}"},)
        return replace(selection, selection_mode="file_fallback", fallback_reasons=failed)
