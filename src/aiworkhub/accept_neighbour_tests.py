"""Neighbour tests of a candidate's changed modules, run at accept (NF-2026-01814).

Card validation runs only the tests the card names, so an accepted card could
break a neighbouring test that only the full suite ran, and each such break
cost a later repair commit. ``accept_review`` therefore asks
:func:`select_neighbour_tests` for the tests Source Graph ``testmap`` relates to
the candidate's changed ``src/`` modules that the declared validation does not
already name, and runs them once on the combined tree with
:func:`run_neighbour_tests`.

The selection reuses :mod:`aiworkhub.card_contract_advice`'s testmap pass --
the same freshness check, query budget, payload parsing and score floor -- and
keeps no testmap client of its own. It selects only the files pytest collects by default
(test_*.py and *_test.py), and it never raises: an unavailable index or no
related test yields an empty selection with a named ``reason``, which the lane
records and which does not block acceptance. A selected run that fails, or that
returns no evidence, refuses the accept with ``neighbour_tests_failed:``, unless
every node still red after the serial rerun also fails on a full checkout of
canonical HEAD: that is recorded as ``base_red`` and does not refuse (NF-2026-02101).

NF-2026-02220: when :mod:`aiworkhub.test_impact_select`'s recorded map is fresh for
every changed path, its selection replaces the testmap ranking (``lane: impact_map``);
otherwise the ranking above decides unchanged (``lane: structural``), with the reason.
A collected test the map lacks or records stale always runs whole; any other recorded
path the map records stale sends the decision to the structural lane.

NF-2026-01130: a test that reaches a changed name only through a re-exporting module
and a fake (``monkeypatch.setattr(server.core, ...)``, ``"_prepared_quality_review"``)
runs whole in the reach tier, and node ids of such a file fold into it unless every
site lies in a selected node. A candidate-added or -changed test file whose every
selected node skipped in the run is recorded as ``unexecuted``, not as passed.
"""

from __future__ import annotations

import ast
import json
import os
import posixpath
import re
import stat
import time
import uuid
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from contextlib import AbstractContextManager, ExitStack, contextmanager
from dataclasses import dataclass, field, replace
from itertools import islice
from pathlib import Path
from typing import Any

from . import accept_neighbour_direct as _direct
from . import accept_neighbour_nodes as _nodes
from . import card_contract_advice as _advice
from . import finalize_retry_dispatch as _finalizer
from . import host_heavy_slots
from . import test_impact_select as _impact
from . import worker_workspace as _workspace
from .platform_io import is_windows
from .sdlc_attribution import is_test_path
from .task_templates import split_command_argv
from .toolchain_authority import RECEIPT_CARD_KEY
from .validation_skip_audit import (
    SKIP_REASONS_UNREADABLE,
    VALIDATION_ENV_SKIPPED,
    is_environment_reason,
    parse_skip_line,
    skip_location_path,
)
from .worker_workspace import ValidationRunError, WorkspaceError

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
# NF-2026-02560: the finalization neighbour run's first candidate attempt loads the
# test-impact recorder; its rows refresh the canonical map incrementally at accept.
IMPACT_RECORDER_ARG = "-paiworkhub.test_impact_recorder"
IMPACT_RECORDED_KEY = "impact_recorded"
IMPACT_SHARD_KEY = "impact_shard"
# Repository-wide invariants no testmap links to one module; they run whenever
# a src/ module changed and do not count against the neighbour cap.
INVARIANT_TESTS = ("tests/test_module_size_ratchet.py", "tests/test_os_dependency_boundary.py")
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
    ContractTierRule(
        "tool_surface",
        TIER_TRIGGER_CHANGED,
        CONTRACT_GATE_MODULES,
        ("tests/test_mcp_tool_metadata_tdqs.py", "tests/test_stdio_tools_list_parity_nf01642.py"),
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
)
# A module larger than this is not parsed for its relative imports; the rule then
# treats the import set as unknown and selects its tests (fail closed).
TIER_IMPORT_SCAN_MAX_BYTES = 4 * 1024 * 1024
# NF-2026-01947: a test that loads a changed module by path ("<stem>.py") has no
# testmap import edge, and a NAME_MAX_LINES ratchet on a module with many related
# tests can rank below the neighbour cap. Both run whenever their module changed,
# outside the neighbour cap and under their own ceiling.
MAX_REFERENCING_TESTS = 12
REFERENCING_SCAN_MAX_BYTES = 1024 * 1024
# NF-2026-02777: a test binding a changed src/ module's ``<STEM>_MAX_LINES`` ratchet is
# pinned into the neighbour set with this reason (measured: the seam ratchet of
# worker_workspace.py was deferred at accept). A bare path mention is only ranked.
RATCHET_BINDING_REASON = "ratchet_binding"
# The ``referencing_reason`` prefix of a failed scan; the dev budget then cuts nothing.
REFERENCING_SCAN_FAILED = "referencing_scan_failed"
_TESTS_DIR = "tests"
# The tail of a module-level ``<STEM>_MAX_LINES = <int>`` binding (optionally
# annotated); ``_stem_patterns`` puts the upper-cased changed stems in front of it.
_RATCHET_BINDING = r"_MAX_LINES[ \t]*(?::[^=\n]*)?=[ \t]*\d[\d_]*[ \t]*(?:#.*)?$"
_REPARSE_POINT = 0x400  # FILE_ATTRIBUTE_REPARSE_POINT: a Windows symlink or junction
NEIGHBOUR_FAILURE_PREFIX = "neighbour_tests_failed:"
# NF-2026-02319/02547: evidence key of a green run's env-skipped items; the host
# stage routes exactly these to the host (host_validation_stage).
ENV_SKIPPED_KEY = "env_skipped"
NEIGHBOUR_FAILURE_DETAIL_CHARS = 4000
MAX_REPORTED_FAILURES = 20
# NF-2026-01037: how many red node ids are parsed from a run (validation_runner's
# digest carries at least this many); MAX_REPORTED_FAILURES caps only what a
# refusal reports.
MAX_RERUN_NODES = 200
# NF-2026-02740: a red set past this many nodes refuses without the serial rerun,
# and still-red nodes past MAX_BASE_RED_NODES refuse without the base-tree run:
# proving hundreds of nodes one by one held a heavy slot for tens of minutes.
MAX_FLAKY_RERUN_NODES = 20
MAX_BASE_RED_NODES = 10
_FIRST_FAILURE_CHARS = 500
# Neighbour refactor Phase 1.2: the impact lane's mark for paths the map lacks, and the
# reach/direct reason when the fresh map decides for every changed path instead.
_UNMAPPED_MARK = ";structural_for_unmapped:"
MAP_DECIDES_REASON = "impact_map_decides"
# NF-2026-02558: a refusal names each reported node's first error line, capped per
# node and shrunk to this head before any failed node is dropped from the detail.
_NODE_REASON_CHARS = 200
_NODE_REASON_MIN_CHARS = 40
# NF-2026-02558: the base_red rule could not run because the red run named no
# rerunnable failed nodes; recorded so a refusal never leaves base_red unexplained.
# NF-2026-02583: this is the prefix only; ``_rerun_plan`` appends the one reason
# naming which early exit fired.
RERUN_NOT_ATTEMPTED = "rerun_not_attempted:"
# NF-2026-02757: one wall-clock ceiling (time.monotonic seconds, from the stage's first
# candidate attempt) over the candidate run, the flaky rerun and the base-red run. Once
# spent before the rerun or the base-red step, neither starts: the refusal names this
# reason and the nodes it defers (``deferred_nodes``) for the post-accept sweep.
NEIGHBOUR_STAGE_BUDGET_SECONDS = 300
NEIGHBOUR_STAGE_BUDGET_EXHAUSTED = "neighbour_stage_budget_exhausted"
# NF-2026-02757: every failed node of the first attempt is an environment fault; the
# candidate command ran once and neither rerun nor base-red was started.
ENVIRONMENT_FAILURE_NOT_RERUN = "environment_failure_not_rerun"
# A selected path becomes one argv token of ``python -m pytest``; anything
# needing quoting is not a test path this lane runs.
_TEST_PATH = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_./-]*\.py")
# pytest's default python_files (test_*.py, *_test.py): the only test files CI collects.
_COLLECTED_TEST_PATH = re.compile(r"(?:.*/)?(?:test_[^/]*|[^/]*_test)\.py")
# NF-2026-02408: a summary line, optionally behind an xdist ``[gw3]`` worker prefix
# (and its ``[ 50%]`` progress marker); matched over ANSI-stripped text.
_PYTEST_FAILURE = re.compile(
    r"^(?:\[gw\d+\][ \t]+(?:\[[ \t]*\d+%\][ \t]+)?)?(?:FAILED|ERROR) (\S+)", re.MULTILINE
)
# NF-2026-01037: pytest's final ``==== 3 failed, 1 error in 1.20s ====`` totals line,
# and the failed/error counts inside it.
_PYTEST_TOTALS_LINE = re.compile(r"^=+ (.*\bin [\d.]+s\b.*?) =+[ \t]*$", re.MULTILINE)
_PYTEST_RED_COUNT = re.compile(r"\b(\d+) (failed|errors?)\b")
# CSI sequences (colours, cursor moves) and two-byte ESC sequences.
_ANSI_ESCAPE = re.compile(r"\x1b(?:\[[0-?]*[ -/]*[@-~]|[@-Z\\-_])")
_OUTPUT_TAIL_CHARS = 3000
# A failed node id re-run as one argv token: a selected path, optionally ``::name``,
# with nothing a command line would need to quote. ``{}`` and ``~`` stay literal
# inside a token (no brace list, not word-initial), so ids like ``t[HEAD~1]`` rerun.
_NODE_ID = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_./-]*\.py(?:::[A-Za-z0-9_.:\[\]/,+={}~-]+)?")
# NF-2026-01001: a neighbour run executes in an isolated tree nested under the
# owner's checkout (.aiworkhub/runtime/worktrees/...). Without an explicit config
# pytest walks up from the tree and may adopt the ENCLOSING checkout's pyproject,
# rootdir and conftest. Both pins are relative to the run's cwd -- the tree -- so
# the candidate, rerun and base commands stay byte-identical (digest reuse unchanged).
NEIGHBOUR_CONFIG_ARGS = "--rootdir=. --config-file=pyproject.toml"
# pytest's own config lookup order; the first one present in the tree is pinned.
_PYTEST_CONFIG_FILES = ("pytest.ini", ".pytest.ini", "pyproject.toml", "tox.ini", "setup.cfg")
# A refusal naming one of these, or a rootdir/configfile outside the tree, is an
# environment suspect: still blocking (unknown never excuses), but not blamed on
# the candidate without saying so.
ENVIRONMENT_MARKERS = ("forbidden_component",)
_PYTEST_CONFIG_PATH = re.compile(r"\b(rootdir|configfile|inifile):[ \t]*([^,\r\n]+)")
# A node id a refusal may report: a ``.py`` file, optionally ``::<name>`` with any
# non-space characters (``_NODE_ID`` is the narrower argv-safe rerun form).
_REPORTED_NODE = re.compile(r"(?:[A-Za-z]:)?[^\s:]+\.py(?:::\S+)?")
# A neighbour run is its own one-command contract: the card's evidence roles and
# its toolchain receipt are bound to the card's own validation list.
_CARD_ONLY_KEYS = ("validation_roles", "work_kind", RECEIPT_CARD_KEY)
# NF-2026-02220: the lane that decided the ranked part of a selection -- the recorded
# test-impact map when it is fresh for every changed path, else the structural lane.
LANE_IMPACT_MAP = "impact_map"
LANE_STRUCTURAL = "structural"
# The impact lane is uncapped (never narrower than the selector), so its one argv must
# stay under the 32767-character Windows command line; node ids fold to files first.
MAX_IMPACT_COMMAND_CHARS = 24_000
# A declared pytest run with any of these may collect less than the files it names, or
# (--co, --collect-only, --collectonly, --setup-only, --setup-plan, --fixtures,
# --fixtures-per-test, --markers, -h, --help, --version) executes no test at all, so its
# names never excuse an impacted test from the neighbour run.
_NARROWING_OPTIONS = frozenset(
    {"-k", "-m", "--deselect", "--ignore", "--ignore-glob", "--lf", "--last-failed",
     "--sw", "--stepwise", "--co", "--collect-only", "--setup-only", "--setup-plan",
     "--fixtures", "--fixtures-per-test", "--markers", "-h", "--help", "--version",
     "--collectonly", "--sw-skip", "--stepwise-skip"}
)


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

    def evidence(self) -> dict[str, Any]:
        ranked = (
            len(self.tests)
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
        return record


def _empty(reason: str, limit: int, **extra: Any) -> NeighbourSelection:
    return NeighbourSelection(tests=(), reason=reason, limit=limit, **extra)


def _bounded_limit(limit: Any) -> int:
    if isinstance(limit, bool) or not isinstance(limit, int):
        return DEFAULT_NEIGHBOUR_LIMIT
    return max(0, min(limit, MAX_NEIGHBOUR_TESTS))


def _production_paths(changed_paths: Iterable[Any]) -> list[str]:
    paths = {_advice._normalize_path(path) for path in changed_paths}
    return sorted(
        path
        for path in paths
        if path.startswith("src/") and path.endswith(".py") and not is_test_path(path)
    )


# NF-2026-02298: a candidate that changed only vscode-extension/extension.js ran no
# neighbour test at accept, though a Python test reads that file (84831f41). Every changed
# non-test path outside src/**.py is now a selector path. Documentation (.md, .rst) keeps
# today's behaviour: CONTRACT_TIER_RULES owns it. conftest.py is a test-tree file.
_DOC_SUFFIXES = (".md", ".rst")
_NON_SOURCE_PREFIXES = (".git/", ".aiworkhub/runtime/")
# A basename that appears in too many unrelated tests to name its file; only the
# repo-relative path matches for these.
_GENERIC_BASENAMES = frozenset(
    {"__init__.py", "__main__.py", "conftest.py", "main.py", "index.js", "setup.py",
     "package.json", "package-lock.json", "tsconfig.json", "config.json", "settings.json"}
)
_MIN_BASENAME_CHARS = 8


def _non_python_paths(changed_paths: Iterable[Any]) -> list[str]:
    """Changed non-test paths that are not ``src/**.py`` modules or documentation."""
    paths = {_advice._normalize_path(path) for path in changed_paths}
    return sorted(
        path
        for path in paths
        if path
        and not (path.startswith("src/") and path.endswith(".py"))
        and not path.endswith(_DOC_SUFFIXES)
        and not path.startswith(_NON_SOURCE_PREFIXES)
        and path.rsplit("/", 1)[-1] != "conftest.py"
        and not is_test_path(path)
    )


def _distinctive_basename(path: str) -> str:
    """The basename of ``path`` when a bare mention of it names that file, else ``""``.

    A test that spells ``extension.js`` without the directory still loads that file
    in practice, so the basename matches too -- unless it is short or one of the
    ``_GENERIC_BASENAMES`` every package has, where a bare mention proves nothing.
    """
    name = path.rsplit("/", 1)[-1]
    if len(name) < _MIN_BASENAME_CHARS or name in _GENERIC_BASENAMES:
        return ""
    return name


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
    bounded = _bounded_limit(limit)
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
        # tree and fails closed.
        if not map_decides:
            direct, direct_omitted, direct_reason = _direct_importers(
                Path(repo_root), changed_paths, declared_commands, bounded,
                candidate_root if reach_ok and not selection.reach_omitted else None,
                changed=changed,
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
    return _with_dev_budget(selection, changed_paths, declared_commands)


# NF-2026-02734: the budget's fill order; a file takes the first tier any of its
# entries belongs to. The referencing tier (a test loading or ratcheting a changed
# module by its path) names the changed module as directly as an importer does, so
# it fills beside reach/direct. Every entry no tier claims is the ranked lane's.
_BUDGET_TIER_CHANGED = 0  # candidate-changed tests, each changed module's primary test
_BUDGET_TIER_REACH = 1  # reach, direct importers, referencing
_BUDGET_TIER_INVARIANT = 2  # INVARIANT_TESTS, contract gate, contract tier
_BUDGET_TIER_RANKED = 3  # the impact-map or structural ranking


def _entry_file(entry: str) -> str:
    """A selected entry's file part, posix form (node ids of one file share it)."""
    return entry.partition("::")[0].replace("\\", "/")


def _with_dev_budget(
    selection: NeighbourSelection,
    changed_paths: Iterable[Any],
    declared_commands: Sequence[str],
) -> NeighbourSelection:
    """NF-2026-02734: cut ``selection`` to :data:`DEV_NEIGHBOUR_BUDGET_FILES` files.

    Under budget the tests are returned untouched. Over it, whole files are kept in
    tier order (``_BUDGET_TIER_*``, then the selection's own order) until the budget
    is spent; a file a declared run collects whole costs nothing. The kept entries
    keep their selection order; every other entry is in ``deferred_tests``. Never
    raises: a failure keeps the uncut selection and names why (nothing is dropped).
    """
    try:
        return _apply_dev_budget(selection, changed_paths, declared_commands)
    except Exception as exc:  # an unknown cost never drops a test: the selection runs uncut
        return replace(
            selection,
            budget_files=DEV_NEIGHBOUR_BUDGET_FILES,
            budget_reason=f"{DEV_BUDGET_PREFIX}_failed:{type(exc).__name__}",
        )


def _apply_dev_budget(
    selection: NeighbourSelection,
    changed_paths: Iterable[Any],
    declared_commands: Sequence[str],
) -> NeighbourSelection:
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


def _map_state(root: Path, digests: Mapping[str, Any], path: str) -> str:
    """``""`` when the map records ``path`` as ``root`` holds it now, else why not."""
    recorded = digests.get(path)
    target = root / path
    if recorded is None:
        absent = not target.exists() and not target.is_symlink()
        return "" if absent and _impact.is_test_module(path) else "unmapped"
    data = target.read_bytes() if target.is_file() else None
    return "" if _impact.content_digest(data) == recorded else "stale"


_CANDIDATE_INDEX_GIT_TIMEOUT_SECONDS = 120


def _read_candidate_index(candidate: Path) -> tuple[frozenset[str], frozenset[str]] | None:
    """NF-2026-02662: ``(skip_worktree_paths, tracked_paths)`` of the candidate's index.

    One ``git ls-files -t -z`` call. ``None`` -- unknown, so the caller keeps the
    file-only presence check -- on any git error, a non-zero exit, an empty index, or
    an entry that is not ``<tag> <path>`` or carries an undecodable byte.
    """
    try:
        result = _workspace._run(
            ["git", "-C", str(candidate), "ls-files", "-t", "-z"],
            cwd=candidate, timeout=_CANDIDATE_INDEX_GIT_TIMEOUT_SECONDS,
            phase="neighbour_impact_candidate_index",
        )
    except Exception:  # unknown is never present
        return None
    if result.returncode != 0 or not isinstance(result.stdout, str):
        return None
    skipped: set[str] = set()
    tracked: set[str] = set()
    for entry in result.stdout.split("\x00"):
        if not entry:
            continue
        tag, separator, path = entry.partition(" ")
        if len(tag) != 1 or not separator or not path or "�" in path:
            return None
        tracked.add(path)
        if tag == "S":
            skipped.add(path)
    if not tracked:
        return None
    return frozenset(skipped), frozenset(tracked)


class _CandidatePresence:
    """NF-2026-02662: whether the candidate holds a path, its index read at most once.

    A file in the candidate is present. So is a path the candidate's index marks
    skip-worktree (sparse worker worktree): it is unchanged from the candidate's
    ``HEAD`` and the tests run later in the full combined tree. With
    ``untracked_ok``, a path the index does not track at all is host environment
    (ignored build output), never candidate content, so it counts as present too.
    An unreadable index leaves only the file check (fail closed).
    """

    def __init__(self, candidate: Path) -> None:
        self.candidate = candidate
        self._index: tuple[frozenset[str], frozenset[str]] | None = None
        self._read = False

    def holds(self, path: str, *, untracked_ok: bool) -> bool:
        if (self.candidate / path).is_file():
            return True
        if not self._read:
            self._read = True
            self._index = _read_candidate_index(self.candidate)
        if self._index is None:
            return False
        skipped, tracked = self._index
        return path in skipped or (untracked_ok and path not in tracked)


def _impact_tests(
    candidate: Path,
    selected: Mapping[str, Any],
    declared_commands: Sequence[str],
    *,
    presence: _CandidatePresence | None = None,
    changed: Iterable[str] = (),
) -> tuple[tuple[str, ...], str]:
    """The selector's tests as argv tokens, minus the files a declared run collects whole.

    A node id needing quotes folds into its file, an invariant test's node ids into
    the whole invariant file, and every node id into its file when the argv would
    pass ``MAX_IMPACT_COMMAND_CHARS``: each fold runs more, never less. A selected
    test that is not a present, collected file is a named reason, never dropped.
    NF-2026-02662: an unchanged test the candidate's index marks skip-worktree is
    present (``presence``); a changed test must be a file in ``candidate``.
    """
    whole = _pytest_whole_files(declared_commands)
    changed_set = frozenset(changed)
    entries: list[str] = []
    for entry in sorted(selected):
        file = entry.split("::", 1)[0]
        if not (
            _TEST_PATH.fullmatch(file)
            and _COLLECTED_TEST_PATH.fullmatch(file)
            and (
                (candidate / file).is_file()
                if presence is None or file in changed_set
                else presence.holds(file, untracked_ok=False)
            )
        ):
            return (), f"impact_map_unrunnable:{entry}"
        if _advice._covers(whole, file):
            continue
        folded = file in INVARIANT_TESTS or not _NODE_ID.fullmatch(entry)
        entries.append(file if folded else entry)
    tests = _absorbed(entries)
    if len(" ".join(tests)) > MAX_IMPACT_COMMAND_CHARS:
        tests = _absorbed([test.split("::", 1)[0] for test in tests])
    if len(" ".join(tests)) > MAX_IMPACT_COMMAND_CHARS:
        return (), f"impact_map_selection_too_wide:{len(tests)}"
    return tests, ""


def _absorbed(entries: Sequence[str]) -> tuple[str, ...]:
    """``entries`` once each, in order, with a selected whole file absorbing its node ids."""
    files = {entry for entry in entries if "::" not in entry}
    return tuple(
        dict.fromkeys(
            entry for entry in entries
            if "::" not in entry or entry.split("::", 1)[0] not in files
        )
    )


def _short_cluster_narrows(arg: str) -> bool:
    """A short-option cluster such as ``-qk expr`` or ``-vm slow`` that holds -k, -m or -h.

    Conservative: a stray k/m/h inside an attached short value also counts, which only
    runs more neighbour tests, never fewer.
    """
    return arg.startswith("-") and not arg.startswith("--") and any(c in "kmh" for c in arg[1:])


def _pytest_whole_files(declared_commands: Sequence[str]) -> list[str]:
    """The paths a declared ``pytest`` run collects whole.

    Stricter than ``card_contract_advice._command_names``: a non-pytest command, a
    ``::`` node id or a run with a ``_NARROWING_OPTIONS`` option names nothing, so
    the declared runs never excuse an impacted test they would not run.
    """
    names: list[str] = []
    for command in declared_commands:
        if not isinstance(command, str):
            continue
        tokens = [token.strip("\"'") for token in split_command_argv(command)]
        runner = next(
            (
                index for index, token in enumerate(tokens)
                if token.replace("\\", "/").rsplit("/", 1)[-1] == "pytest"
            ),
            None,
        )
        if runner is None:
            continue
        args = tokens[runner + 1 :]
        if any(
            arg.split("=", 1)[0] in _NARROWING_OPTIONS or _short_cluster_narrows(arg)
            for arg in args
        ):
            continue
        for arg in args:
            name = "" if arg.startswith("-") or "::" in arg else _advice._normalize_path(arg)
            if name:
                names.append(name)
    return names


def _with_invariants(
    root: Path,
    selection: NeighbourSelection,
    changed_paths: Iterable[Any],
    declared_commands: Sequence[str],
) -> NeighbourSelection:
    if selection.limit == 0 or not _production_paths(changed_paths):
        return selection
    named = set(
        _advice._command_names(
            command for command in declared_commands if isinstance(command, str)
        )
    )
    present = set(selection.tests)
    invariant = tuple(
        test
        for test in INVARIANT_TESTS
        if test not in named and test not in present and (root / test).is_file()
    )
    if not invariant:
        return selection
    return replace(selection, tests=selection.tests + invariant, invariant=invariant)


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


def _with_contract_tier(
    root: Path,
    selection: NeighbourSelection,
    changed_paths: Iterable[Any],
    declared_commands: Sequence[str],
    candidate_root: Path | str | None,
) -> NeighbourSelection:
    """NF-2026-02245: append the contract-tier tests a changed path triggers.

    ``CONTRACT_TIER_RULES`` is read in table order; each rule test is added at most
    once, outside the neighbour cap, with the reason of the first rule that selected
    it. A test the declared validation names or the selection already holds as a
    whole file is not run twice, and ranked node ids of an added test fold into the
    whole file. A rule test missing from ``root`` is named in
    ``contract_tier_skipped`` and adds nothing.
    """
    if selection.limit == 0:
        return selection
    changed = sorted({_advice._normalize_path(path) for path in changed_paths} - {""})
    if not changed:
        return selection
    named = _advice._command_names(
        command for command in declared_commands if isinstance(command, str)
    )
    # NF-2026-02698: the repository's declared rules follow the static table. A malformed
    # declaration is named in ``contract_tier_reason`` and never narrows the static rules.
    declared: tuple[ContractTierRule, ...] = ()
    policy_reason = ""
    try:
        declared = declared_tier_rules(root)
    except Exception as exc:
        policy_reason = f"{CONTRACT_TIER_PREFIX}_policy_invalid:{str(exc)[:120]}"
    present = set(selection.tests)
    added: dict[str, str] = {}
    skipped: dict[str, str] = {}
    for rule in CONTRACT_TIER_RULES + declared:
        trigger = _tier_trigger(rule, root, changed, candidate_root)
        if not trigger:
            continue
        for test in rule.tests:
            if test in added or test in skipped or test in present:
                continue
            if _advice._covers(named, test):
                continue
            if not (root / test).is_file():
                # A static tree guard is AIWorkHub's own: a repository that does not carry
                # it has no such inventory to run, so that absence is not a finding. A
                # declared rule's missing test is the repository's own claim and is named.
                if rule.trigger == TIER_TRIGGER_TREE_INVENTORY and rule in CONTRACT_TIER_RULES:
                    continue
                skipped[test] = f"{CONTRACT_TIER_PREFIX}_missing:{rule.rule}"
                continue
            added[test] = f"{CONTRACT_TIER_PREFIX}:{rule.rule}:{trigger}"
    if not added and not skipped:
        return replace(selection, contract_tier_reason=policy_reason) if policy_reason else selection
    kept = tuple(test for test in selection.tests if test.split("::", 1)[0] not in added)
    folded = len(selection.tests) - len(kept)
    node_count = selection.node_count
    if selection.selection_mode == "node":
        node_count = max(0, node_count - folded)
    return replace(
        selection,
        tests=kept + tuple(added),
        related_count=max(0, selection.related_count - folded),
        node_count=node_count,
        contract_tier=tuple(added),
        contract_tier_reasons=tuple(
            {"test": test, "reason": reason} for test, reason in added.items()
        ),
        contract_tier_skipped=tuple(
            {"test": test, "reason": reason} for test, reason in skipped.items()
        ),
        contract_tier_reason=policy_reason,
    )


def _tier_trigger(
    rule: ContractTierRule,
    root: Path,
    changed: Sequence[str],
    candidate_root: Path | str | None,
) -> str:
    """The changed path(s) that trigger ``rule``, as one bounded reason token, or ``""``."""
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


def _relative_import_change(root: Path, path: str, candidate_root: Path | str | None) -> str:
    """``new_relative_import`` when the candidate adds a relative import to ``path``.

    ``""`` when it adds none; ``unverified`` when either copy cannot be read or no
    candidate copy was given -- an unknown import set selects the rule's tests.
    """
    if candidate_root is None:
        return "unverified"
    before = _relative_imports(root / path)
    after = _relative_imports(Path(candidate_root) / path)
    if before is None or after is None:
        return "unverified"
    return TIER_TRIGGER_NEW_RELATIVE_IMPORT if after - before else ""


def _relative_imports(path: Path) -> frozenset[tuple[int, str, str]] | None:
    """Every ``from .x import y`` binding of ``path``; empty when absent, None when unreadable."""
    try:
        status = os.lstat(path)
    except FileNotFoundError:
        return frozenset()
    except OSError:
        return None
    if (
        _is_link(status)
        or not stat.S_ISREG(status.st_mode)
        or status.st_size > TIER_IMPORT_SCAN_MAX_BYTES
    ):
        return None
    try:
        tree = ast.parse(path.read_bytes())
    except (OSError, SyntaxError, ValueError):
        return None
    return frozenset(
        (node.level, node.module or "", alias.name)
        for node in ast.walk(tree)
        if isinstance(node, ast.ImportFrom) and node.level
        for alias in node.names
    )


def _is_added_test(root: Path, path: str, candidate_root: Path | str | None) -> bool:
    """A changed ``tests/**.py`` file ``root`` lacks and the candidate (when given) holds."""
    if not (path.startswith(f"{_TESTS_DIR}/") and path.endswith(".py")):
        return False
    if os.path.lexists(root / path):
        return False
    return candidate_root is None or os.path.lexists(Path(candidate_root) / path)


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

    section = repo_policy.load_policy(repo_root).get("accept", {})
    return tuple(
        ContractTierRule(
            row["rule"], TIER_TRIGGER_TREE_INVENTORY, tuple(row["roots"]), tuple(row["tests"])
        )
        for row in section.get("contract_tier_rules", ())
    )


def contract_tier_drift(
    changed_paths: Iterable[Any],
    added_paths: Iterable[Any] = (),
    repo_root: Path | str | None = None,
) -> dict[str, tuple[str, ...]]:
    """NF-2026-02517: rule name -> the paths of ``changed_paths`` inside that rule's inputs.

    For canonical drift between two commits there is no candidate tree to compare,
    so this is the fail-closed superset of :func:`_tier_trigger` over
    ``CONTRACT_TIER_RULES``: a path in a rule's ``paths`` or ``tests`` triggers it
    whatever changed (a ``new_relative_import`` rule included), an ``added_test``
    rule fires on every ``tests/**.py`` path in ``added_paths``, and a
    ``tree_inventory`` rule on every path under one of its root globs (NF-2026-02698).
    With ``repo_root`` the repository's declared rules join the table; a malformed
    declaration raises :class:`~aiworkhub.repo_policy.RepoPolicyError`, never skips.
    """
    changed = sorted({_advice._normalize_path(path) for path in changed_paths} - {""})
    added = {_advice._normalize_path(path) for path in added_paths}
    declared = declared_tier_rules(repo_root) if repo_root is not None else ()
    hits: dict[str, tuple[str, ...]] = {}
    for rule in CONTRACT_TIER_RULES + declared:
        if rule.trigger in (TIER_TRIGGER_CHANGED, TIER_TRIGGER_NEW_RELATIVE_IMPORT):
            touched = [path for path in changed if path in rule.paths or path in rule.tests]
        elif rule.trigger == TIER_TRIGGER_ADDED_TEST:
            touched = [
                path
                for path in changed
                if path in rule.tests
                or (
                    path in added
                    and path.startswith(f"{_TESTS_DIR}/")
                    and path.endswith(".py")
                )
            ]
        elif rule.trigger == TIER_TRIGGER_TREE_INVENTORY:
            touched = [
                path for path in changed if path in rule.tests or _under_any_root(path, rule.paths)
            ]
        else:  # an unknown trigger is a table defect: name it rather than skip the rule
            raise ValueError(f"unknown contract tier trigger: {rule.trigger}")
        if touched:
            hits[rule.rule] = tuple(touched)
    return hits


def _added_importer_stems(
    root: Path, candidate_root: Path | str | None, changed_paths: Iterable[Any]
) -> set[str]:
    """NF-2026-01146: the stems of src/ modules that import a module this candidate adds.

    A module the candidate adds (absent under ``root``) is imported by existing modules
    whose own tests copy module lists as file-name literals (``"worker_workspace.py"`` in
    ``tests/test_worker_workspace.py``). The import exists only in the candidate tree, so
    the importers are read there; their stems join the referencing stems. Without a
    candidate tree no import is visible and nothing is added.
    """
    if candidate_root is None:
        return set()
    added = [path for path in _production_paths(changed_paths) if not (root / path).is_file()]
    modules = _direct.changed_modules(added)
    if not modules:
        return set()
    packages = sorted({module.split(".", 1)[0] for module in modules})
    sources = [
        item
        for package in packages
        for item in _tree_files(
            Path(candidate_root), f"src/{package}", lambda child: child.endswith(".py"), bounded=False
        )
    ]
    importers, _module_aliases, _name_aliases = _direct.scan_reexporters(
        sources, modules, frozenset(), workers=_scan_workers(len(sources))
    )
    return {name.rsplit(".", 1)[-1] for name in importers}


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
    holds it. A test that only names the module's path is ranked and capped as before.
    """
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


def _stem_patterns(stems: Sequence[str]) -> tuple[re.Pattern[str], re.Pattern[str]]:
    """The ``<stem>.py`` file-name literal as a word, and the ``<STEM>_MAX_LINES`` ratchet."""
    literal = re.compile(
        "|".join(rf"(?<![A-Za-z0-9_]){re.escape(stem)}\.py(?![A-Za-z0-9_])" for stem in stems)
    )
    ratchet = re.compile(
        "^(?:" + "|".join(re.escape(stem.upper()) for stem in stems) + ")" + _RATCHET_BINDING,
        re.MULTILINE,
    )
    return literal, ratchet


def _referencing_rank(
    text: str, literal: re.Pattern[str], ratchet: re.Pattern[str]
) -> int | None:
    """0 for a ratchet named for a changed module, 1 for a path-loading test, else None."""
    if ratchet.search(text):
        return 0
    if literal.search(text):
        return 1
    return None


def _structural_pin_patterns(
    production: Sequence[str],
) -> tuple[tuple[str, str, re.Pattern[str]], ...]:
    """NF-2026-02777: each changed ``src/`` module path, its ``<STEM>_MAX_LINES`` needle
    and the module-level ratchet binding pattern :func:`_stem_patterns` owns. The path is
    only the pin's reported changed path; it is never matched literally."""
    stems = ((path, path.rsplit("/", 1)[-1][: -len(".py")]) for path in production)
    return tuple(
        (path, f"{stem.upper()}_MAX_LINES", _stem_patterns([stem])[1]) for path, stem in stems
    )


def _structural_pin(
    text: str, patterns: Sequence[tuple[str, str, re.Pattern[str]]]
) -> tuple[str, str] | None:
    """NF-2026-02777: ``(reason, changed path)`` when ``text`` pins its test, else ``None``.

    Only a test binding a changed module's ``<STEM>_MAX_LINES`` ratchet pins, as
    ``ratchet_binding``: it checks the file itself (line count, seam names), so no rank
    cap, budget or reuse may move it out of the accept run. A test that merely names the
    module's repo path is ranked and capped by :func:`_referencing_rank`, never pinned.
    """
    for path, needle, ratchet in patterns:
        if needle in text and ratchet.search(text):
            return RATCHET_BINDING_REASON, path
    return None


def _is_link(status: os.stat_result) -> bool:
    """A symlink, or on Windows any reparse point such as a junction."""
    attributes = getattr(status, "st_file_attributes", 0)
    return stat.S_ISLNK(status.st_mode) or bool(attributes & _REPARSE_POINT)


def _collected_tests(root: Path, *, bounded: bool = True) -> list[tuple[str, Path]]:
    """Collected test files under ``root/tests``, sorted, never through a link.

    When ``bounded``, files over ``REFERENCING_SCAN_MAX_BYTES`` are skipped; an
    unreadable directory raises, and the caller records that the scan failed.
    """
    return _tree_files(
        root,
        _TESTS_DIR,
        lambda child: bool(_TEST_PATH.fullmatch(child) and _COLLECTED_TEST_PATH.fullmatch(child)),
        bounded=bounded,
    )


def _tree_files(
    root: Path, relative_top: str, keep: Callable[[str], bool], *, bounded: bool = True
) -> list[tuple[str, Path]]:
    """Regular files under ``root/relative_top`` whose repo-relative path ``keep`` accepts,
    sorted, never through a link; ``bounded`` skips files over
    ``REFERENCING_SCAN_MAX_BYTES``. An unreadable directory raises."""
    top = root / relative_top
    try:
        status = os.lstat(top)
    except FileNotFoundError:
        return []
    if _is_link(status) or not stat.S_ISDIR(status.st_mode):
        return []
    found: list[tuple[str, Path]] = []
    pending = [(top, relative_top)]
    while pending:
        directory, relative = pending.pop()
        with os.scandir(directory) as entries:
            for entry in entries:
                child = f"{relative}/{entry.name}"
                status = entry.stat(follow_symlinks=False)
                if _is_link(status):
                    continue
                if stat.S_ISDIR(status.st_mode):
                    pending.append((Path(entry.path), child))
                elif (
                    stat.S_ISREG(status.st_mode)
                    and (not bounded or status.st_size <= REFERENCING_SCAN_MAX_BYTES)
                    and keep(child)
                ):
                    found.append((child, Path(entry.path)))
    return sorted(found)


def _changed_tests(changed_paths: Iterable[Any]) -> tuple[str, ...]:
    """NF-2026-01130: the collected test files among ``changed_paths``; ``()`` when unreadable."""
    try:
        paths = {_advice._normalize_path(path) for path in changed_paths}
    except Exception:  # bookkeeping for the run's evidence: it never fails the selection
        return ()
    return tuple(
        sorted(
            path for path in paths
            if path.startswith(f"{_TESTS_DIR}/")
            and _TEST_PATH.fullmatch(path)
            and _COLLECTED_TEST_PATH.fullmatch(path)
        )
    )


def _read_source(path: Path) -> str | None:
    """One module's text; ``None`` when absent. An unreadable file raises (named by the caller)."""
    try:
        return path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None


def _changed_names(
    root: Path, production: Sequence[str], candidate_root: Path | str | None
) -> tuple[frozenset[str], tuple[str, ...]]:
    """``(names, problems)``: the changed names of ``production`` between ``root`` and
    ``candidate_root``, and every reason they are incomplete, each ``<problem>:<path>``.

    A problem is ``unreadable:<error>``, or what :func:`changed_symbols` names
    (``unparseable:``, ``unnamed_change``, ``module_level``). Without
    ``candidate_root`` no name is known (the caller treats that as unknown too).
    The reach and direct tiers share one result (NF-2026-02540): parsed once.
    """
    if candidate_root is None:
        return frozenset(), ()
    names: set[str] = set()
    problems: list[str] = []
    for path in production:
        try:
            old, new = _read_source(root / path), _read_source(Path(candidate_root) / path)
        except (OSError, UnicodeDecodeError) as exc:  # unknown names: the attribute rule stays
            problems.append(f"unreadable:{type(exc).__name__}:{path}")
            continue
        found, problem = _direct.changed_symbols(old, new)
        names |= found
        if problem:
            problems.append(f"{problem}:{path}")
    return frozenset(names), tuple(problems)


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


def _read_test(path: Path) -> str:
    """The head of one test file; an unreadable one reads as empty, so only it ranks None."""
    try:
        with open(path, encoding="utf-8", errors="replace") as handle:
            return handle.read(REFERENCING_SCAN_MAX_BYTES)
    except OSError:
        return ""


def _scan_workers(count: int) -> int:
    """Threads for ``count`` reads: a quarter of the cores stay free for the accept."""
    return max(1, min(count, (os.cpu_count() or 1) * 3 // 4))


def _direct_importers(
    root: Path,
    changed_paths: Iterable[Any],
    declared_commands: Sequence[str],
    limit: int,
    candidate_root: Path | str | None = None,
    *,
    changed: tuple[frozenset[str], tuple[str, ...]] | None = None,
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
    """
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
        kept = related + unseen
        omitted = len(found) - len(kept)
        reason = f"{_direct.DIRECT_UNRELATED_REASON}:omitted={omitted}" if omitted else ""
        return kept, omitted, reason
    if len(found) <= _direct.DIRECT_IMPORTER_CAP:
        return _direct.cap_direct(found)
    ranked, unranked = _overflow_order(found, scores, why)
    kept, omitted, reason = _direct.cap_direct(ranked)
    return kept, omitted, reason + unranked


def _testmap_scores(
    root: Path, production: Sequence[str], named: Any
) -> tuple[dict[str, float] | None, str, bool]:
    """NF-2026-02540: ``(scores, why, complete)`` from the ranked lane's testmap lookup.

    ``scores`` maps a related test to its best score, or is ``None`` with ``why``
    (the exception name, or ``testmap_not_answered``) when the testmap gave no answer.
    ``complete`` is true only when every changed production path was consulted and
    answered, so a score of 0 proves the testmap relates the test to no changed path.
    """
    try:
        consulted = tuple(production[: _advice.MAX_PRODUCTION_PATHS])
        _freshness, best, unavailable, answered = _testmap_related(root, consulted, named)
    except Exception as exc:  # unknown ranking: never presented as one
        return None, type(exc).__name__, False
    if not answered:  # an unanswered testmap is no ranking: never present it as one
        return None, "testmap_not_answered", False
    scores = {test: float(score) for test, (score, _path) in best.items()}
    complete = not unavailable and len(production) <= _advice.MAX_PRODUCTION_PATHS
    return scores, "", complete


def _by_score(found: Iterable[str], scores: Mapping[str, float]) -> tuple[str, ...]:
    """``found`` by testmap score, highest first, ties by path."""
    return tuple(sorted(found, key=lambda test: (-scores.get(test, 0.0), test)))


def _overflow_order(
    found: Sequence[str], scores: Mapping[str, float] | None, why: str
) -> tuple[tuple[str, ...], str]:
    """``found`` ordered for an overflow cut, and ``""`` or ``:unranked:<why>``.

    The one definition the reach and direct overflow cuts share: :func:`_by_score`
    with the scores of :func:`_testmap_scores`; when the testmap gave none, ``found``
    keeps its order and the suffix names why.
    """
    if scores is None:
        return tuple(found), f":unranked:{why}"
    return _by_score(found, scores), ""


def _testmap_related(
    root: Path, consulted: Sequence[str], named: Any, freshness: Any = None
) -> tuple[Any, dict[str, Any], list[Any], bool]:
    """The ranked lane's testmap lookup: ``(freshness, best, unavailable, answered)``.

    ``best`` maps a test path to ``(score, path)``. Both the ranked lane and the
    direct tier's overflow order read scores here. ``freshness`` is read when not
    given, and the call raises when it cannot be read.
    """
    if freshness is None:
        freshness = _advice._freshness_states(root, tuple(consulted))
    best, unavailable, _truncated, answered = _advice._related_tests(
        root, tuple(consulted), freshness, named
    )
    return freshness, best, list(unavailable), bool(answered)


def _with_direct(
    selection: NeighbourSelection, direct: tuple[str, ...], omitted: int, reason: str
) -> NeighbourSelection:
    """Append the direct importers no entry covers; every existing entry stays as it is.

    A file is covered by an equal entry or by a node id of it (``file::...``), so a
    node id is never replaced by its file and the order above never changes.
    """
    if not direct and not omitted and not reason:
        return selection
    covered = {test.split("::", 1)[0] for test in selection.tests}
    added = tuple(test for test in direct if test not in covered)
    return replace(
        selection,
        tests=selection.tests + added,
        direct=direct,
        direct_omitted=omitted,
        direct_reason=reason,
        direct_added=len(added),
    )


# NF-2026-02695: eaec5f77 was accepted while tests/test_worker_workspace.py had 16
# failures -- the structural lane's cap ranked the changed module's own test file out
# and no later tier added it. Each changed module's primary test file now runs last,
# outside ``limit``, unless a declared run or an existing entry already covers it.
PRIMARY_TEST_PREFIX = "primary_test"


def _primary_test_path(path: str) -> str:
    """``tests/test_<stem>.py``: the primary test file of production module ``path``.

    No stem-to-test helper existed in this module when the tier was added.
    """
    stem = posixpath.splitext(posixpath.basename(path))[0]
    return f"{_TESTS_DIR}/test_{stem}.py"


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


def _with_nodes(
    root: Path,
    candidate_root: Path,
    selection: NeighbourSelection,
    freshness: Mapping[str, str],
    named: Sequence[str],
) -> NeighbourSelection:
    """NF-2026-02102: the impacted test nodes replace the ranked files only when
    every production path maps to nodes; any fallback keeps the file selection."""
    nodes, reasons = _nodes.select_nodes(
        root, candidate_root, selection.production_paths, freshness
    )
    files = {node: node.split("::", 1)[0] for node in nodes}
    kept = tuple(
        node for node in nodes
        if files[node] not in INVARIANT_TESTS and not _advice._covers(named, files[node])
    )
    reasons += tuple(
        {"path": node, "reason": "node_unrunnable"}
        for node in kept
        if not (
            _NODE_ID.fullmatch(node)
            and _COLLECTED_TEST_PATH.fullmatch(files[node])
            and (root / files[node]).is_file()
        )
    )
    # Node ids come from the canonical index: a candidate-edited test file may lack them.
    same = {
        f: _nodes.unchanged_in_candidate(root, candidate_root, f) for f in {files[n] for n in kept}
    }
    reasons += tuple(
        {"path": node, "reason": "test_file_changed_in_candidate"}
        for node in kept if not same[files[node]]
    )
    if reasons:
        return replace(selection, selection_mode="file_fallback", fallback_reasons=reasons)
    return replace(
        selection, tests=kept, reason="" if kept else "no_related_tests",
        related_count=len(kept), selection_mode="node", node_count=len(kept),
    )


def neighbour_width(tests: Sequence[str]) -> int:
    """xdist workers for one neighbour run (NF-2026-02069, NF-2026-02434, NF-2026-02489).

    ``max(1, min(distinct test files, elastic_run_cores(cores),
    bounded_xdist_workers()))`` with ``cores`` sampled now. On a busy or
    unmeasured host ``host_heavy_slots.elastic_run_cores`` is one heavy slot's
    core budget (``per_run_cores``), so ``slot_count`` concurrent runs together
    stay within ``cores - per_run_cores``; on an idle host it widens to the cores
    measured idle less a headroom fraction (NF-2026-02617). Host CPU is sampled
    only when the file count and the memory bound both exceed ``per_run_cores``,
    since widening cannot change a smaller result. A run never starts more
    workers than it has files, and the result never exceeds
    ``validation_runner.bounded_xdist_workers()`` for the same host facts, so the
    memory bound of the worker lane applies here too. Width changes only speed:
    which tests run and their verdicts do not depend on it.
    """
    from . import host_heavy_slots
    from .validation_runner import bounded_xdist_workers

    files = {str(test).split("::", 1)[0] for test in tests}
    cores = os.cpu_count() or 1
    ceiling = min(len(files), bounded_xdist_workers())
    budget = host_heavy_slots.per_run_cores(cores)
    if ceiling > budget:
        budget = host_heavy_slots.elastic_run_cores(cores)
    return max(1, min(ceiling, budget))


def _neighbour_config_args(tree: str | os.PathLike[str] | None) -> str:
    """The rootdir/config pin for a run in ``tree`` (NF-2026-01001).

    ``None`` keeps ``NEIGHBOUR_CONFIG_ARGS``. Otherwise the first config file
    present in ``tree`` in pytest's own lookup order is pinned, relative to the
    tree; a tree with none pins only ``--rootdir=.``, never a missing file.
    """
    if tree is None:
        return NEIGHBOUR_CONFIG_ARGS
    root = Path(tree)
    for name in _PYTEST_CONFIG_FILES:
        if (root / name).is_file():
            return f"--rootdir=. --config-file={name}"
    return "--rootdir=."


def neighbour_command(
    tests: Sequence[str],
    *,
    serial: bool = False,
    tree: str | os.PathLike[str] | None = None,
    record_impact: bool = False,
) -> str:
    """One ``python -m pytest`` over ``tests`` with an explicit ``-n`` width.

    The width is always stated, so the repository's ``-n auto`` addopts never
    decides it; ``serial`` is ``-n 0``. ``-rfEs`` keeps the FAILED/ERROR summary
    lines even when a consumer ``addopts`` sets a narrower ``-r`` (NF-2026-02435)
    and the SKIPPED reasons the lane's env-skip audit reads: a command-line ``-r``
    replaces the lane's ``-rs`` addopts, so it must ask for ``s`` (NF-2026-02598).
    The config pin (:func:`_neighbour_config_args`) ties rootdir and config to
    ``tree``, the tree the command runs in, never an enclosing checkout's
    (NF-2026-01001); candidate, rerun and base pass the same ``tree``.
    ``record_impact`` loads the test-impact recorder (NF-2026-02560), as one
    dash token so no argv parser takes the plugin name for a test path.
    """
    width = 0 if serial else neighbour_width(tests)
    plugin = f" {IMPACT_RECORDER_ARG}" if record_impact else ""
    return (
        f"python -m pytest -n {width} -rfEs{plugin} {_neighbour_config_args(tree)} "
        + " ".join(tests)
        + " -q"
    )


def neighbour_authority(card: Mapping[str, Any], command: str) -> dict[str, Any]:
    """The card with ``command`` as its only validation and no card-bound keys."""
    authority = {key: value for key, value in card.items() if key not in _CARD_ONLY_KEYS}
    authority["validation"] = [command]
    return authority


def _strip_ansi(text: str) -> str:
    return _ANSI_ESCAPE.sub("", text)


def _digest_entries(row: Mapping[str, Any]) -> tuple[list[tuple[str, str]], int]:
    """``(test, short-summary line)`` pairs and the omitted count of a row's digest.

    The line mirrors the pytest short-summary format the tail regex captures:
    ``FAILED|ERROR <node>[ - <message>]``, from the digest item's own kind/message.
    """
    digest = row.get("pytest_failure_digest")
    if not isinstance(digest, Mapping):
        return [], 0
    failures = digest.get("failures")
    if not isinstance(failures, (list, tuple)):
        return [], 0
    omitted = digest.get("omitted")
    omitted_count = omitted if isinstance(omitted, int) and omitted > 0 else 0
    entries: list[tuple[str, str]] = []
    seen: set[str] = set()
    for item in failures:
        if not isinstance(item, Mapping):
            continue
        name = item.get("test")
        if not isinstance(name, str) or not name.strip() or name in seen:
            continue
        seen.add(name)
        kind = "ERROR" if str(item.get("kind") or "").lower() == "error" else "FAILED"
        message = item.get("message")
        line = f"{kind} {name}"
        if isinstance(message, str) and message.strip():
            line = f"{line} - {message.strip()}"
        entries.append((name, line))
    # NF-2026-01037: a digest over its message cap also lists the bare node ids,
    # so a red set up to MAX_RERUN_NODES can be matched against the totals.
    nodeids = digest.get("nodeids")
    for name in nodeids if isinstance(nodeids, (list, tuple)) else ():
        if isinstance(name, str) and name.strip() and name not in seen:
            seen.add(name)
            entries.append((name, f"FAILED {name}"))
            omitted_count = max(0, omitted_count - 1)
    return entries, omitted_count


def _digest_has_clipped_test(rows: Iterable[Mapping[str, Any]]) -> bool:
    """NF-2026-01166: whether any row's digest carries an item flagged ``test_clipped``."""
    for row in rows:
        digest = row.get("pytest_failure_digest")
        failures = digest.get("failures") if isinstance(digest, Mapping) else None
        if not isinstance(failures, (list, tuple)):
            continue
        if any(isinstance(item, Mapping) and item.get("test_clipped") for item in failures):
            return True
    return False


def _failed_tests(
    rows: Iterable[Mapping[str, Any]], limit: int = MAX_REPORTED_FAILURES
) -> tuple[list[str], str]:
    """Failed test names: the digest first, the tail regex as fallback and top-up.

    The 4 KB output tails can miss the summary lines of a large run, while every
    row carries a digest parsed from the full stdout. A row whose digest names no
    test, or whose digest dropped some (``omitted > 0``), is also scanned with
    ``_PYTEST_FAILURE``; new names are merged deduped. At most ``limit`` names
    are returned.
    """
    failed: list[str] = []
    first_line = ""
    for row in rows:
        entries, omitted = _digest_entries(row)
        for node, line in entries:
            if not first_line:
                first_line = line
            if node not in failed and len(failed) < limit:
                failed.append(node)
        if entries and not omitted:
            continue
        for key in ("stdout_tail", "stderr_tail"):
            raw = row.get(key)
            if not isinstance(raw, str):
                continue
            text = _strip_ansi(raw)
            for match in _PYTEST_FAILURE.finditer(text):
                node = match.group(1)
                if not first_line:
                    first_line = text[match.start() :].split("\n", 1)[0]
                if node not in failed and len(failed) < limit:
                    failed.append(node)
    return failed[:limit], first_line[:_FIRST_FAILURE_CHARS]


def _node_reasons(rows: Iterable[Mapping[str, Any]], nodes: Sequence[str]) -> dict[str, str]:
    """NF-2026-02558: each of ``nodes``' first error line, bounded, in ``nodes`` order.

    Read from the same summary lines :func:`_failed_tests` parses (the digest
    first, the ANSI-stripped tails after); a line with a ``- <message>`` part
    beats a bare ``FAILED <node>`` one. The reason is that message, else the bare
    line, so a node with no recorded message is still named, never invented.
    """
    wanted = [str(node) for node in nodes][:MAX_REPORTED_FAILURES]
    lines: dict[str, str] = {}

    def offer(node: str, line: str) -> None:
        if node in wanted and (node not in lines or (" - " in line and " - " not in lines[node])):
            lines[node] = line

    for row in rows:
        for node, line in _digest_entries(row)[0]:
            offer(node, line)
        for key in ("stdout_tail", "stderr_tail"):
            raw = row.get(key)
            if not isinstance(raw, str):
                continue
            text = _strip_ansi(raw)
            for match in _PYTEST_FAILURE.finditer(text):
                offer(match.group(1), text[match.start() :].split("\n", 1)[0].strip())
    reasons: dict[str, str] = {}
    for node in wanted:
        head, sep, message = lines.get(node, "").partition(" - ")
        reason = (message if sep else head).strip()
        if reason:
            reasons[node] = reason[:_NODE_REASON_CHARS]
    return reasons


def _reasons_of(value: Any) -> dict[str, str]:
    """A recorded ``failure_reasons`` map, bounded and string-typed; ``{}`` otherwise."""
    if not isinstance(value, Mapping):
        return {}
    return {
        str(node): str(reason)[:_NODE_REASON_CHARS]
        for node, reason in list(value.items())[:MAX_REPORTED_FAILURES]
        if str(reason).strip()
    }


def _red(rows: Sequence[Mapping[str, Any]]) -> bool:
    return any(row.get("returncode") != 0 or row.get("timed_out") for row in rows)


def _env_skipped_only(rows: Sequence[Mapping[str, Any]]) -> bool:
    """True when every red row is a sandbox env-skip row whose pytest exit was 0.

    NF-2026-02319: an AppContainer-skipped neighbour test rewrites its green row to
    ``returncode`` None (NF-2026-02307), but pytest itself exited 0, so every
    collected non-skipped test passed. A timed-out row, a real non-zero returncode,
    or an env-skip row whose ``pytest_returncode`` is not 0 is never excused.
    """
    red = [row for row in rows if row.get("returncode") != 0 or row.get("timed_out")]
    return bool(red) and all(
        row.get(VALIDATION_ENV_SKIPPED)
        and row.get("pytest_returncode") == 0
        and not row.get("timed_out")
        for row in red
    )


# NF-2026-01130: 9c900786 added a real-OS test that skipped wherever it ran, and the green
# row counted it as a passing neighbour. A test file the candidate added or changed whose
# every selected node reported SKIPPED in every row of the run is recorded under
# ``unexecuted`` (node ids, skip reasons) and left out of ``passed_neighbours``; a file
# whose skips cannot be attributed is named under ``unexecuted_unknown``, never passed.
# Unchanged files keep the plain green / ``_env_skipped_only`` reading.
_RAN_OUTCOMES = ("passed", "failed", "errors", "xfailed", "xpassed")
_SKIPPED, _RAN, _UNKNOWN = "skipped", "ran", "unknown"
_MAX_SKIP_REASON_CHARS = 300


def _location_line(location: str) -> int | None:
    """The line of a ``path:line`` skip location; ``None`` for a bare ``path``."""
    _head, separator, tail = location.strip().rpartition(":")
    return int(tail) if separator and tail.isascii() and tail.isdigit() else None


def _row_skips(row: Mapping[str, Any]) -> tuple[list[tuple[str | None, int | None, str]], bool]:
    """Every ``(path, line, reason)`` skip a row reports, and whether they account for the
    row's own skipped count: pytest's ``-rs`` lines, else the env-skip audit's entries."""
    entries: list[tuple[str | None, int | None, str]] = []
    counted = 0
    for key in ("stdout_tail", "stderr_tail"):
        raw = row.get(key)
        for line in _strip_ansi(raw).splitlines() if isinstance(raw, str) else ():
            parsed = parse_skip_line(line)
            if parsed is not None:
                count, location, reason = parsed
                counted += count
                entries.append((skip_location_path(location), _location_line(location), reason))
    complete = True
    if not entries:
        for item in row.get("env_skipped_tests") or ():
            if not isinstance(item, Mapping):
                continue
            location, reason = str(item.get("location") or ""), str(item.get("reason") or "")
            count = item.get("count")
            counted += count if isinstance(count, int) and not isinstance(count, bool) else 0
            complete = complete and reason != SKIP_REASONS_UNREADABLE
            entries.append((skip_location_path(location), _location_line(location), reason))
    outcomes = row.get("pytest_outcomes")
    expected = outcomes.get("skipped") if isinstance(outcomes, Mapping) else None
    return entries, complete and (not isinstance(expected, int) or expected <= counted)


def _file_skip_verdict(
    row: Mapping[str, Any],
    test: str,
    spans: Sequence[tuple[str, int, int]] | None,
    only_file: bool,
) -> tuple[str, frozenset[str], frozenset[str]]:
    """``(verdict, skipped node suffixes, reasons)`` of one changed ``test`` in one row.

    ``spans`` are the selected nodes of the file (``None`` when it cannot be parsed).
    A row that ran only this file decides by its outcome counts. Otherwise its skip
    locations are mapped onto ``spans``: every node covered is ``skipped``; a skip
    the spans cannot place (a fixture, helper or module-level skip) leaves an
    uncovered node ``unknown``, as does a skip report that misses some skips.
    """
    entries, complete = _row_skips(row)
    mine = [
        (line, reason[:_MAX_SKIP_REASON_CHARS]) for path, line, reason in entries if path == test
    ]
    reasons = frozenset(reason for _line, reason in mine)
    every = frozenset(suffix for suffix, _start, _end in spans or ())
    outcomes = row.get("pytest_outcomes")
    if only_file and isinstance(outcomes, Mapping):
        ran = sum(
            value for key in _RAN_OUTCOMES
            if isinstance(value := outcomes.get(key), int) and not isinstance(value, bool)
        )
        skipped = outcomes.get("skipped")
        if ran == 0 and isinstance(skipped, int) and skipped > 0:
            return _SKIPPED, every, reasons
        if ran > 0:
            return _RAN, frozenset(), frozenset()
    if not mine:
        return (_RAN if complete else _UNKNOWN), frozenset(), frozenset()
    if spans is None:
        return _UNKNOWN, frozenset(), reasons
    covered: set[str] = set()
    placed = True
    for line, _reason in mine:
        inside = {s for s, start, end in spans if line is not None and start <= line <= end}
        covered |= inside
        placed = placed and bool(inside)
    if every and covered >= every:
        return _SKIPPED, every, reasons
    return (_RAN if placed and complete else _UNKNOWN), frozenset(), frozenset()


def _with_unexecuted(
    evidence: dict[str, Any],
    selection: NeighbourSelection,
    rows: Sequence[Mapping[str, Any]],
    tree: str | None,
) -> dict[str, Any]:
    """:func:`_record_unexecuted`, whose own failure is named instead of raised."""
    try:
        return _record_unexecuted(evidence, selection, rows, tree)
    except Exception as exc:  # unknown is never passed: every changed test is then unknown
        ran = {test.split("::", 1)[0] for test in selection.tests}
        changed = [test for test in selection.changed_tests if test in ran]
        if changed:
            evidence["unexecuted_unknown"] = changed
            evidence["unexecuted_reason"] = f"unexecuted_scan_failed:{type(exc).__name__}"
            evidence["passed_neighbours"] = [
                test for test in selection.tests if test.split("::", 1)[0] not in set(changed)
            ]
        return evidence


def _record_unexecuted(
    evidence: dict[str, Any],
    selection: NeighbourSelection,
    rows: Sequence[Mapping[str, Any]],
    tree: str | None,
) -> dict[str, Any]:
    """Record the selected test files this run never executed (see above).

    A changed test file that every row skipped is ``unexecuted``. NF-2026-01146: any other
    selected file that every row skipped for an environment reason only (a host-only skip, say)
    is ``skipped_neighbours``, named rather than counted as passed. Unknown is never success:
    a changed file that no row shows running is ``unexecuted_unknown``.
    """
    whole = {test for test in selection.tests if "::" not in test}
    picked: dict[str, set[str]] = {}
    for test in selection.tests:
        file, _sep, node = test.partition("::")
        if node:
            picked.setdefault(file, set()).add(node)
    files = whole | set(picked)
    if not files or not rows:
        return evidence
    changed = [test for test in selection.changed_tests if test in files]
    others = sorted(files.difference(changed))
    unexecuted: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []
    unknown: list[str] = []
    for test in [*changed, *others]:
        spans = _direct.file_node_spans(Path(tree) / test) if tree else None
        if spans is not None and test not in whole:  # only the selected nodes of it ran
            spans = tuple(span for span in spans if span[0] in picked[test])
        verdicts = [_file_skip_verdict(row, test, spans, files == {test}) for row in rows]
        if all(verdict == _SKIPPED for verdict, _nodes, _reasons in verdicts):
            reasons = {reason for _v, _n, found in verdicts for reason in found}
            record = {
                "test": test,
                "nodes": sorted({f"{test}::{n}" for _v, found, _r in verdicts for n in found}),
                "reasons": sorted(reasons)[:MAX_REPORTED_FAILURES],
            }
            if test in changed:
                unexecuted.append(record)
            elif reasons and all(is_environment_reason(reason) for reason in reasons):
                skipped.append(record)  # NF-2026-01146 (c): a host-only skip, named not passed
        elif test in changed and not any(verdict == _RAN for verdict, _nodes, _reasons in verdicts):
            unknown.append(test)
    if unexecuted:
        evidence["unexecuted"] = unexecuted
    if skipped:
        evidence["skipped_neighbours"] = skipped
    if unknown:
        evidence["unexecuted_unknown"] = unknown
    held = {row["test"] for row in (*unexecuted, *skipped)} | set(unknown)
    if held:
        evidence["passed_neighbours"] = [
            test for test in selection.tests if test.split("::", 1)[0] not in held
        ]
    return evidence


def _attempt(
    run: Callable[[Any, Mapping[str, Any], Mapping[str, Any]], list[dict[str, Any]]],
    workspace: Any,
    card: Mapping[str, Any],
    command: str,
    route_metadata: Mapping[str, Any],
) -> tuple[list[dict[str, Any]], str, bool]:
    """One run: its rows, its error text, and whether a red result may be re-run.

    Only a plain red run -- returned rows, or a bare ``ValidationRunError``
    carrying them -- is a test verdict; any other refusal is not re-run.
    """
    try:
        authority = neighbour_authority(card, command)
        return [dict(row) for row in run(workspace, authority, route_metadata)], "", True
    except WorkspaceError as exc:
        rows = [dict(row) for row in getattr(exc, "results", None) or []]
        return rows, str(exc) or type(exc).__name__, type(exc) is ValidationRunError


def _output_tail(rows: Sequence[Mapping[str, Any]]) -> str:
    """The last ``_OUTPUT_TAIL_CHARS`` of the first red row that names no node id.

    NF-2026-02408: stdout_tail then stderr_tail, ANSI stripped, so a refusal whose
    ``failed`` list is empty still shows what pytest printed.
    """
    for row in rows:
        if row.get("returncode") == 0 and not row.get("timed_out"):
            continue
        parts = [
            _strip_ansi(text)
            for text in (row.get("stdout_tail"), row.get("stderr_tail"))
            if isinstance(text, str) and text
        ]
        if parts and not any(_PYTEST_FAILURE.search(part) for part in parts):
            return "\n".join(parts)[-_OUTPUT_TAIL_CHARS:]
    return ""


# Lexically absolute: POSIX ``/x``, Windows ``C:\x`` / ``C:/x``, or a UNC ``\\x``.
_ABSOLUTE_PATH = re.compile(r"(?:[A-Za-z]:)?[\\/]")


def _tree_root(workspace: Any) -> str | None:
    """The tree a neighbour run executes in, or ``None`` when ``workspace`` names none."""
    path = getattr(workspace, "path", None)
    return os.fspath(path) if isinstance(path, (str, os.PathLike)) and str(path) else None


def _outside_tree(value: str, tree: str | None) -> bool:
    """Whether pytest's reported ``value`` path is absolute and not within ``tree``.

    Lexical and case-folded on both separators; an unknown tree judges nothing.
    """
    raw = value.strip().strip("'\"")
    if not tree or not _ABSOLUTE_PATH.match(raw):
        return False

    def key(text: str) -> str:
        return text.replace("\\", "/").rstrip("/").casefold()

    path, root = key(raw), key(tree)
    return path != root and not path.startswith(root + "/")


def _environment_cause(text: str, tree: str | None) -> str:
    """The first environment cause ``text`` names, or ``""``."""
    for marker in ENVIRONMENT_MARKERS:
        if marker in text:
            return marker
    for match in _PYTEST_CONFIG_PATH.finditer(text):
        if _outside_tree(match.group(2), tree):
            return f"{match.group(1)}_outside_tree:{match.group(2).strip()}"
    return ""


def _environment_suspects(
    rows: Sequence[Mapping[str, Any]], tree: str | None
) -> tuple[set[str], str, str, str]:
    """``(nodes, cause, output tail, scope)`` of the red rows naming an environment cause.

    NF-2026-01001: a node is suspect when its own summary line names a cause; when
    no node line does, every red node of that row is. ``cause`` and the tail are
    the first such row's; ``("", "")`` means no red row named one. ``scope`` is
    ``"node"`` when node lines named the cause, ``"row"`` when any row fell back
    to all of its red nodes, ``""`` when nothing is suspect.
    """
    nodes: set[str] = set()
    cause = tail = scope = ""
    for row in rows:
        if row.get("returncode") == 0 and not row.get("timed_out"):
            continue
        texts = [
            _strip_ansi(text)
            for text in (row.get("stdout_tail"), row.get("stderr_tail"))
            if isinstance(text, str) and text
        ]
        lines = list(_digest_entries(row)[0])
        for text in texts:
            lines += [
                (match.group(1), text[match.start() :].split("\n", 1)[0])
                for match in _PYTEST_FAILURE.finditer(text)
            ]
        whole = "\n".join([*texts, *(line for _node, line in lines)])
        row_cause = _environment_cause(whole, tree)
        if not row_cause:
            continue
        named = {node for node, line in lines if _environment_cause(line, tree)}
        if named:
            nodes |= named
            scope = scope or "node"
        else:
            nodes |= {node for node, _line in lines}
            scope = "row"
        if not cause:
            cause, tail = row_cause, whole[-_OUTPUT_TAIL_CHARS:]
    return nodes, cause, tail, scope


# NF-2026-02574: the cause keys ``_view_detail`` emits before everything else, so the
# 500-char head of the stored error text always carries them.
_DETAIL_HEAD_KEYS = ("failure_kind", "cause", "exit_code")


def _fit_detail(detail: dict[str, Any]) -> str:
    """``detail`` as JSON within ``NEIGHBOUR_FAILURE_DETAIL_CHARS``, trimming the
    output tail first and then the test list, never the JSON structure."""
    text = json.dumps(detail)
    # NF-2026-02488: a neighbour command lists every selected test file and alone can
    # exceed the bound, which used to empty first_failure and output_tail. Shorten it
    # to its head plus a ``...(+N more)`` marker first, then give the test list up
    # before the tail, so the cause (first_failure, output_tail) survives.
    command = detail.get("command")
    command_cap = NEIGHBOUR_FAILURE_DETAIL_CHARS // 8
    shortened = False
    if len(text) > NEIGHBOUR_FAILURE_DETAIL_CHARS and isinstance(command, str):
        tokens = command.split()
        if len(command) > command_cap and len(tokens) > 1:
            kept = len(tokens) - 1
            while kept > 1 and len(json.dumps(" ".join(tokens[:kept]))) > command_cap:
                kept -= 1
            detail["command"] = " ".join(tokens[:kept]) + f" ...(+{len(tokens) - kept} more)"
            text = json.dumps(detail)
            shortened = True
    while shortened and len(text) > NEIGHBOUR_FAILURE_DETAIL_CHARS and detail["tests"]:
        detail["tests"] = detail["tests"][:-1]
        text = json.dumps(detail)
    tail = detail.get("output_tail")
    if len(text) > NEIGHBOUR_FAILURE_DETAIL_CHARS and tail:
        # JSON escaping makes the cost per char vary: keep the longest suffix that fits.
        low, high = 0, len(tail)
        while low < high:
            mid = (low + high + 1) // 2
            detail["output_tail"] = tail[-mid:]
            if len(json.dumps(detail)) <= NEIGHBOUR_FAILURE_DETAIL_CHARS:
                low = mid
            else:
                high = mid - 1
        if low:
            detail["output_tail"] = tail[-low:]
        else:
            del detail["output_tail"]
        text = json.dumps(detail)
    while len(text) > NEIGHBOUR_FAILURE_DETAIL_CHARS and detail["tests"]:
        detail["tests"] = detail["tests"][:-1]
        text = json.dumps(detail)
    # Long node ids in ``failed`` or a JSON-escaped (non-ASCII) base_red_refused /
    # first_failure can still overflow: keep the first failure name, halve the texts.
    def _trimmable() -> bool:
        return len(detail["failed"]) > 1 or len(detail.get("environment_suspect_nodes") or ()) > 1

    # NF-2026-02757: the deferred node list shrinks from its end; ``deferred_node_count``
    # keeps every dropped id counted.
    deferred = detail.get("deferred_nodes")
    while len(text) > NEIGHBOUR_FAILURE_DETAIL_CHARS and isinstance(deferred, list) and deferred:
        deferred = deferred[:-1]
        detail["deferred_nodes"] = deferred
        text = json.dumps(detail)
    # NF-2026-02558: per-node reasons shrink before any failed node is dropped:
    # halve the texts down to a short head, then drop reasons from the end.
    reasons = detail.get("failure_reasons")
    while len(text) > NEIGHBOUR_FAILURE_DETAIL_CHARS and isinstance(reasons, dict) and reasons:
        if max(len(value) for value in reasons.values()) > _NODE_REASON_MIN_CHARS:
            reasons = {
                node: value[: max(_NODE_REASON_MIN_CHARS, len(value) // 2)]
                for node, value in reasons.items()
            }
        else:
            reasons = dict(list(reasons.items())[:-1])
        detail["failure_reasons"] = reasons
        text = json.dumps(detail)
    if isinstance(reasons, dict) and not reasons:
        del detail["failure_reasons"]
        text = json.dumps(detail)
    while len(text) > NEIGHBOUR_FAILURE_DETAIL_CHARS and _trimmable():
        if len(detail["failed"]) > 1:
            detail["failed"] = detail["failed"][:-1]
        # NF-2026-01001: the omitted count follows the trimmed list; the suspect list
        # is trimmed on its own, never emptied, so environment_suspect keeps a node.
        if "failed_count" in detail:
            detail["failed_omitted"] = max(0, detail["failed_count"] - len(detail["failed"]))
        if len(detail.get("environment_suspect_nodes") or ()) > 1:
            detail["environment_suspect_nodes"] = detail["environment_suspect_nodes"][:-1]
        text = json.dumps(detail)
    for key in ("base_red_refused", "first_failure"):
        value = detail.get(key)
        while len(text) > NEIGHBOUR_FAILURE_DETAIL_CHARS and value:
            value = value[: len(value) // 2]
            detail[key] = value
            text = json.dumps(detail)
    # Backstop for one node id longer than the bound on its own.
    return text[:NEIGHBOUR_FAILURE_DETAIL_CHARS]


def _refusal(
    tests: Sequence[str],
    rows: Sequence[Mapping[str, Any]],
    error: str,
    default_failed: Sequence[str] = (),
    base_red_refused: str = "",
    *,
    tree: str | None = None,
    deferred: Sequence[str] = (),
) -> WorkspaceError:
    """The ``neighbour_tests_failed:`` refusal naming every red node it can.

    NF-2026-01001: ``failed`` holds only real pytest node ids, at most
    ``MAX_REPORTED_FAILURES``; ``failed_count`` is the run's red count and
    ``failed_omitted`` how many of those ``failed`` does not list. A red row whose
    output names an environment cause (``ENVIRONMENT_MARKERS``, or a pytest
    rootdir/configfile outside ``tree``) adds ``environment_suspect`` with the
    cause, its nodes and the output tail -- the refusal still stands.
    """
    parsed, first_line = _failed_tests(rows, MAX_RERUN_NODES + 1)
    real = [node for node in parsed if _REPORTED_NODE.fullmatch(node)]
    failed = real[:MAX_REPORTED_FAILURES] or [
        node for node in default_failed if _REPORTED_NODE.fullmatch(node)
    ][:MAX_REPORTED_FAILURES]
    failed_count = max(len(parsed) or len(default_failed), _red_totals(rows) or 0)
    fallback = "neighbour_validation_failed" if rows else "neighbour_validation_returned_no_rows"
    detail: dict[str, Any] = {
        "tests": list(tests),
        "failed": failed,
        "failed_count": failed_count,
        "failed_omitted": max(0, failed_count - len(failed)),
        "first_failure": (first_line or error or fallback)[:_FIRST_FAILURE_CHARS],
    }
    suspects, cause, suspect_tail, scope = _environment_suspects(rows, tree)
    if cause:
        detail["environment_suspect"] = True
        detail["environment_cause"] = cause[:_FIRST_FAILURE_CHARS]
        # Not intersected with the capped ``failed``: a suspect beyond it still shows.
        detail["environment_suspect_nodes"] = sorted(
            node for node in suspects if _REPORTED_NODE.fullmatch(node)
        )[:MAX_REPORTED_FAILURES]
        detail["environment_suspect_scope"] = scope
        detail["output_tail"] = suspect_tail
    elif not real:
        tail = _output_tail(rows)
        if tail:
            detail["output_tail"] = tail
    if base_red_refused:
        # NF-2026-02101: why the still-red nodes were not excused as base_red.
        detail["base_red"] = False
        detail["base_red_refused"] = base_red_refused[:_FIRST_FAILURE_CHARS]
    if deferred:
        # NF-2026-02757: the nodes left to the post-accept sweep, capped like ``failed``;
        # the count keeps the omitted ones visible.
        detail["deferred_nodes"] = list(deferred)[:MAX_REPORTED_FAILURES]
        detail["deferred_node_count"] = len(deferred)
    # NF-2026-02558: each reported node's own first error line.
    reasons = _node_reasons(rows, failed)
    if reasons:
        detail["failure_reasons"] = reasons
    return WorkspaceError(NEIGHBOUR_FAILURE_PREFIX + _fit_detail(detail))


def _red_totals(rows: Sequence[Mapping[str, Any]]) -> int | None:
    """The run's failed+errors count from each red row's pytest totals line.

    The digest's ``totals`` is preferred; the stdout tail's final ``== ... in Ns ==``
    line is the fallback. A red row with no parseable totals line yields ``None``:
    an unknown count never vouches for a parsed node list.
    """
    count = 0
    for row in rows:
        digest = row.get("pytest_failure_digest")
        totals = digest.get("totals") if isinstance(digest, Mapping) else None
        if not isinstance(totals, str) or not totals.strip():
            raw = row.get("stdout_tail")
            lines = _PYTEST_TOTALS_LINE.findall(_strip_ansi(raw)) if isinstance(raw, str) else []
            totals = lines[-1] if lines else None
        if not isinstance(totals, str) or not totals.strip():
            if row.get("returncode") != 0 or row.get("timed_out"):
                return None
            continue
        for number, _kind in _PYTEST_RED_COUNT.findall(totals):
            count += int(number)
    return count


def _rerun_plan(
    selection: NeighbourSelection, rows: Sequence[Mapping[str, Any]], rerunnable: bool
) -> tuple[list[str], str]:
    """The failed node ids of a red run worth one serial rerun, and why not.

    NF-2026-01037: up to ``MAX_RERUN_NODES`` nodes parse (NF-2026-02740: at most
    ``MAX_FLAKY_RERUN_NODES`` rerun, any more refuse), independent of the
    ``MAX_REPORTED_FAILURES`` reporting cap. Above that reporting cap the parsed
    node count must equal the run's failed+errors totals (a truncated digest or
    tail refuses). A collection ``ERROR tests/x.py`` row is the file's own node.
    NF-2026-02583: a refusal returns ``([], reason)`` with exactly one reason per
    early exit: ``not_rerunnable``, ``no_rows``, ``clipped_node``, ``no_failed_nodes``,
    ``truncated_node``, ``over_max_nodes:<n>``, ``totals_mismatch`` or
    ``node_outside_selection:<node>``; a rerun returns ``(nodes, "")``.
    """
    if not rerunnable:
        return [], "not_rerunnable"
    if not rows:
        return [], "no_rows"
    # NF-2026-01166: a clipped node id is an identifier pytest cannot find; refuse
    # the whole rerun rather than hand a mangled id to argv.
    if _digest_has_clipped_test(rows):
        return [], "clipped_node"
    nodes, _first = _failed_tests(rows, MAX_RERUN_NODES + 1)
    if not nodes:
        return [], "no_failed_nodes"
    if any(node.endswith("...") for node in nodes):
        return [], "truncated_node"
    if len(nodes) > MAX_RERUN_NODES:
        return [], f"over_max_nodes:{len(nodes)}"
    if len(nodes) > MAX_REPORTED_FAILURES and _red_totals(rows) != len(nodes):
        return [], "totals_mismatch"
    if len(nodes) > MAX_FLAKY_RERUN_NODES:
        return [], f"over_max_nodes:{len(nodes)}"
    outside = _node_outside_selection(nodes, selection.tests)
    if outside:
        return [], f"node_outside_selection:{outside}"
    return nodes, ""


def _rerun_nodes(
    selection: NeighbourSelection, rows: Sequence[Mapping[str, Any]], rerunnable: bool
) -> list[str]:
    """The failed node ids of a red run worth one serial rerun, or ``[]`` to refuse."""
    return _rerun_plan(selection, rows, rerunnable)[0]


def _stage_budget_spent(now: float, stage_started: float) -> bool:
    """Whether the neighbour stage has used ``NEIGHBOUR_STAGE_BUDGET_SECONDS``.

    NF-2026-02757: the budget is one wall-clock ceiling over the candidate run, the
    flaky rerun and the base-red run. ``now`` is a clock reading the stage already
    took (no extra tick); an unreadable reading counts as spent.
    """
    try:
        return float(now) - stage_started >= NEIGHBOUR_STAGE_BUDGET_SECONDS
    except (TypeError, ValueError):
        return True


def _environment_only_failure(rows: Sequence[Mapping[str, Any]], tree: str | None) -> bool:
    """Whether every failed node of a red run is an environment fault.

    NF-2026-02757: the verdict is fail-closed. It needs parsed node ids, one pytest
    red count that equals them (an unparsed failure may be a real one), no clipped
    or truncated id, and every node named by its own summary line as an environment
    cause (scope ``node``): a row-wide guess, a timeout or any unclassified node
    keeps the full rerun and base-red path.
    """
    if any(row.get("timed_out") for row in rows) or _digest_has_clipped_test(rows):
        return False
    nodes, _first = _failed_tests(rows, MAX_RERUN_NODES + 1)
    if not nodes or any(node.endswith("...") for node in nodes):
        return False
    if _red_totals(rows) != len(nodes):
        return False
    suspects, cause, _tail, scope = _environment_suspects(rows, tree)
    return bool(cause) and scope == "node" and set(nodes) <= suspects


def run_neighbour_tests(
    selection: NeighbourSelection,
    card: Mapping[str, Any],
    *,
    finalization_reuse: Mapping[str, Any] | None = None,
    combined_tree: Mapping[str, Any] | None = None,
    request_id: str | None = None,
    candidate_paths: Iterable[Any] | None = None,
    red_resume: Mapping[str, Any] | None = None,
    corrected_paths: Iterable[Any] | None = None,
    **kwargs: Any,
) -> dict[str, Any]:
    """:func:`_run_selection` holding one host slot for the whole stage.

    NF-2026-02551: the run, its serial rerun and the base-red run each queued for
    a slot of their own (81% of one 6257s neighbour stage was queueing); now they
    share one thread-local hold, and the batches inside take no slot of their
    own, so their rows report ``host_slot_wait_seconds`` 0.0 and time only their
    commands. The stage's single wait still counts in the stage-level
    ``duration_seconds``, as it did when it happened inside the first run.
    NF-2026-02582: given the accept's ``combined_tree``, a green finalization
    record of ``request_id`` whose candidate digests equal ``candidate_paths``'
    in this tree narrows the run to the tests whose inputs changed since
    finalization (:func:`_partial_reuse_plan`); any doubt runs them all and names
    why under ``partial_reuse_declined``. A red subset refuses as usual.
    NF-2026-02607: ``red_resume`` (a finalization replay's prior reuse) narrows the
    run the same way from a prior red record (:func:`_red_resume_plan`) and never
    from a green one. A narrowed run records no impact shard, and a red run's
    exception carries the resume fields under :data:`NEIGHBOUR_RESUME_ATTR`.
    NF-2026-02717: ``corrected_paths`` (an accept's manager correction) lets that
    green record narrow a corrected candidate: the corrected paths count as changed.
    """
    if not selection.tests:
        return selection.evidence()
    plan: dict[str, Any] | None = None
    declined = ""
    if red_resume is not None or combined_tree is not None:
        try:
            if red_resume is not None:
                plan = _red_resume_plan(
                    selection, red_resume, combined_tree,
                    workspace=kwargs.get("workspace"), request_id=request_id,
                    candidate_paths=candidate_paths,
                )
            else:
                plan = _partial_reuse_plan(
                    selection, finalization_reuse, combined_tree or {},
                    workspace=kwargs.get("workspace"), request_id=request_id,
                    candidate_paths=candidate_paths, corrected_paths=corrected_paths,
                )
        except _PartialReuseDeclined as exc:
            declined = str(exc)
    discarded: dict[str, Any] = {}
    if plan is not None and kwargs.pop("record_impact", False):
        # A subset run would record a partial impact shard: none is recorded.
        discarded["impact_recording_discarded"] = "partial_neighbour_run"
    if plan is not None and not plan["rerun"]:
        return {**_partial_evidence(selection, plan, None), **discarded}
    subset = selection if plan is None else replace(selection, tests=tuple(plan["rerun"]))
    # NF-2026-02541: a red-resumed stage reruns only the failed nodes, so it waits
    # under the rerun class; every other stage (partial reuse too) stays finalization.
    # The class only rises: inside an accept it is the accept class either way.
    stage_class = (
        host_heavy_slots.RERUN if plan is not None and red_resume is not None
        else host_heavy_slots.FINALIZATION
    )
    # NF-2026-02604: a finalizer publishes that it queues for a host slot (and, via
    # on_wait, that every slot was held), then that it runs; no-ops off a finalizer,
    # where hold is called exactly as before.
    on_wait = _finalizer.slot_wait_stage_callback()
    hold_kwargs: dict[str, Any] = {} if on_wait is None else {"on_wait": on_wait}
    _finalizer.note_stage(_finalizer.FINALIZER_STAGE_NEIGHBOURS_WAITING_SLOT)
    try:
        with host_heavy_slots.slot_priority(stage_class), host_heavy_slots.hold(
            _workspace.MAX_VALIDATION_SECONDS, **hold_kwargs
        ) as slot_wait:
            _finalizer.note_stage(
                _finalizer.FINALIZER_STAGE_NEIGHBOURS_RUNNING,
                len(subset.tests),
                slot_wait_seconds=0.0 if slot_wait is None else slot_wait["waited_seconds"],
            )
            evidence = _run_selection(subset, card, **kwargs)
    except Exception as exc:
        note = (
            _plan_fields(plan) if plan is not None
            else {PARTIAL_REUSE_DECLINED_KEY: declined} if declined else {}
        )
        if note:
            try:
                setattr(exc, NEIGHBOUR_RESUME_ATTR, note)
            except AttributeError:  # an exception without a __dict__ keeps its text
                pass
        raise
    finally:
        _finalizer.note_stage("")
    if slot_wait is not None and "duration_seconds" in evidence:
        evidence["duration_seconds"] = round(
            evidence["duration_seconds"] + slot_wait["waited_seconds"], 3
        )
    if plan is not None:
        # A red subset raised inside _run_selection; one that returned is green --
        # the rule run_finalization_neighbours stamps ``passed`` by, too.
        evidence["passed"] = True
        return {**_partial_evidence(selection, plan, evidence), **discarded}
    if declined:
        evidence[PARTIAL_REUSE_DECLINED_KEY] = declined
    return evidence


def _run_selection(
    selection: NeighbourSelection,
    card: Mapping[str, Any],
    *,
    run: Callable[[Any, Mapping[str, Any], Mapping[str, Any]], list[dict[str, Any]]],
    workspace: Any,
    route_metadata: Mapping[str, Any],
    clock: Callable[[], float] = time.monotonic,
    base_workspace: Callable[[Any, Mapping[str, Any]], AbstractContextManager[Any]] | None = None,
    record_impact: bool = False,
) -> dict[str, Any]:
    """Run the selection through ``run`` and return its evidence.

    ``run`` is the accept's own declared-validation runner, called as
    ``run(workspace, authority, route_metadata)``. A failing, erroring or
    evidence-free run raises ``WorkspaceError("neighbour_tests_failed:" + json)``
    naming the selected and failed tests, so the card stays in review.
    NF-2026-02070: a red run whose failed node ids parse (at most
    ``MAX_FLAKY_RERUN_NODES``, NF-2026-01037/02740) re-runs only those nodes once,
    serially; an all-green rerun is recorded as ``neighbour_flaky_rerun`` and does
    not refuse. NF-2026-02101: nodes still red after that rerun (at most
    ``MAX_BASE_RED_NODES``) run once more on
    a full checkout of canonical HEAD as it is now (``base_workspace``, default
    :func:`base_commit_workspace`); when every one of them fails there too the
    failure is not the candidate's and is recorded as ``base_red`` instead of
    refusing. A base that cannot be built or judged refuses as before.
    NF-2026-02560: ``record_impact`` loads the test-impact recorder in the first
    candidate attempt only; a green one sets ``impact_recorded``. Any other result
    may be the recorder's doing: a red set the serial node rerun re-decides goes
    straight to that rerun, which runs without the recorder (NF-2026-02740);
    anything else runs the plain command once more, which decides everything above
    exactly as without the recorder (``impact_recording_discarded``).
    """
    evidence = selection.evidence()
    if not selection.tests:
        return evidence
    # NF-2026-01001: candidate, rerun and base all pin the candidate tree's config.
    tree = _tree_root(workspace)
    recorded = {"record_impact": True} if record_impact else {}
    command = neighbour_command(selection.tests, tree=tree, **recorded)
    evidence["command"] = command
    started = stage_started = clock()  # NF-2026-02757: the stage budget runs from here
    rows, error, rerunnable = _attempt(run, workspace, card, command, route_metadata)
    if (
        not record_impact
        and rows
        and rerunnable
        and _red(rows)
        and _environment_only_failure(rows, tree)
    ):
        # NF-2026-02757: every failed node is an environment fault, which a rerun or a
        # base-red run cannot change: the candidate command ran exactly once. A
        # recorder-loaded run may be the recorder's doing (NF-2026-02560/02740) and
        # keeps its recorder-free rerun below.
        raise _refusal(
            selection.tests, rows, error, base_red_refused=ENVIRONMENT_FAILURE_NOT_RERUN,
            tree=tree,
        )
    if record_impact:
        if rows and not error and not _red(rows):
            evidence[IMPACT_RECORDED_KEY] = True
        elif not (rows and rerunnable and _env_skipped_only(rows)):
            evidence["impact_recording_discarded"] = "recorded_run_not_green"
            # NF-2026-02740: a red set the serial node rerun below re-decides (that rerun
            # never loads the recorder) is not first rerun in full; only a run without
            # one may be the recorder's doing, and only that reruns plain.
            if not _rerun_plan(selection, rows, rerunnable and _red(rows))[0]:
                command = neighbour_command(selection.tests, tree=tree)
                evidence["command"] = command
                rows, error, rerunnable = _attempt(run, workspace, card, command, route_metadata)
    candidate_ended = clock()  # one reading serves the duration and the budget check
    evidence["duration_seconds"] = round(max(0.0, candidate_ended - started), 3)
    if rows and not error and not _red(rows):
        evidence["validation"] = rows
        return _with_unexecuted(evidence, selection, rows, tree)  # NF-2026-01130
    if rows and rerunnable and _env_skipped_only(rows):
        # NF-2026-02319: an env-skipped green row is evidence, not a refusal.
        evidence["validation"] = rows
        evidence[ENV_SKIPPED_KEY] = [
            dict(item) for row in rows for item in row.get("env_skipped_tests") or ()
        ]
        return _with_unexecuted(evidence, selection, rows, tree)
    nodes, no_rerun_reason = _rerun_plan(selection, rows, rerunnable and _red(rows))
    if not nodes:
        # NF-2026-02558: the base_red rule never ran -- say so instead of nothing.
        # NF-2026-02583: and say which early exit of the rerun planner fired.
        raise _refusal(
            selection.tests,
            rows,
            error,
            base_red_refused=RERUN_NOT_ATTEMPTED + no_rerun_reason,
            tree=tree,
        )
    if _stage_budget_spent(candidate_ended, stage_started):
        # NF-2026-02757: the stage's wall-clock budget is spent; no rerun or base-red
        # is started and the failed nodes are named as deferred, never dropped.
        raise _refusal(
            selection.tests, rows, error,
            base_red_refused=NEIGHBOUR_STAGE_BUDGET_EXHAUSTED, tree=tree, deferred=nodes,
        )
    rerun_command = neighbour_command(nodes, serial=True, tree=tree)
    started = clock()
    # NF-2026-02541: a few failed nodes outrank whole finalization suites for a slot.
    with host_heavy_slots.slot_priority(host_heavy_slots.RERUN):
        rerun_rows, rerun_error, rerun_verdict = _attempt(
            run, workspace, card, rerun_command, route_metadata
        )
    rerun_ended = clock()  # one reading serves the duration and the budget check
    rerun = {
        "nodes": nodes,
        "command": rerun_command,
        "duration_seconds": round(max(0.0, rerun_ended - started), 3),
        "validation": rerun_rows,
    }
    evidence["validation"] = rows
    if not rerun_error and rerun_rows and not _red(rerun_rows):
        evidence["neighbour_flaky_rerun"] = rerun
        return _with_unexecuted(evidence, selection, rows, tree)
    still_red = _rerun_nodes(selection, rerun_rows, rerun_verdict and _red(rerun_rows))
    if still_red and _stage_budget_spent(rerun_ended, stage_started):
        # NF-2026-02757: the stage's wall-clock budget is spent; base-red is not started.
        raise _refusal(
            selection.tests, rerun_rows, rerun_error, default_failed=nodes,
            base_red_refused=NEIGHBOUR_STAGE_BUDGET_EXHAUSTED, tree=tree, deferred=still_red,
        )
    if still_red:
        with host_heavy_slots.slot_priority(host_heavy_slots.RERUN):
            base_red, refused = _base_red(
                still_red, card, run=run, workspace=workspace, route_metadata=route_metadata,
                clock=clock, base_workspace=base_workspace or base_commit_workspace,
            )
    else:
        base_red, refused = None, "rerun_not_a_parseable_test_verdict"
    if not base_red:
        raise _refusal(
            selection.tests, rerun_rows, rerun_error, default_failed=nodes,
            base_red_refused=refused, tree=_tree_root(workspace),
        )
    evidence["neighbour_rerun"] = rerun
    evidence["base_red"] = base_red
    return evidence


@contextmanager
def base_commit_workspace(workspace: Any, card: Mapping[str, Any]) -> Iterator[Any]:
    """A full, write-free checkout of the canonical HEAD, removed on exit.

    The combined tree is built from ``workspace.repo``'s canonical HEAD plus the
    candidate, so HEAD is pinned as it is now, at the neighbour run -- never the
    worker's original ``base_oid``, which would excuse a node canonical already
    fixed and the candidate broke again. No repository or HEAD raises.
    """
    repo = getattr(workspace, "repo", None)
    if not isinstance(repo, (str, os.PathLike)) or not str(repo):
        raise WorkspaceError("neighbour_canonical_head_unavailable")
    head_oid = _workspace._repository_head_oid(Path(repo))
    base_card = {key: value for key, value in card.items() if key not in ("rework_predecessor", "required_outputs")}
    base_card.setdefault("allowed_writes", list(getattr(workspace, "allowed_writes", ())))
    base = replace(
        _workspace.create_workspace(
            Path(repo), f"nbase_{uuid.uuid4().hex[:16]}", base_card, "validation",
            pinned_base_oid=head_oid,
        ),
        allowed_writes=(),
    )
    try:
        # create_workspace seeds a sparse closure; a neighbour test needs the full
        # tree, minus forbidden paths under the card's materialize/checkout rule.
        from . import worker_materialize

        worker_materialize.expand_full_tree(
            base.path, base_card, Path(repo), run=_workspace._run,
            timeout=_workspace.WORKTREE_CREATE_TIMEOUT_SECONDS,
            failure=lambda _detail: WorkspaceError("neighbour_base_full_tree_failed"),
        )
        # NF-2026-02448: the base-red run sees the repo hook's assets like the
        # combined tree; a pinned HEAD has no candidate delta to index.
        base, _prepared = _workspace.prepare_validation_tree(
            base, (), prefix="neighbour_base_"
        )
        yield base
    finally:
        _workspace.cleanup_workspace(base.repo, base.path, base.home)


def _base_red(
    nodes: Sequence[str],
    card: Mapping[str, Any],
    *,
    run: Callable[[Any, Mapping[str, Any], Mapping[str, Any]], list[dict[str, Any]]],
    workspace: Any,
    route_metadata: Mapping[str, Any],
    clock: Callable[[], float],
    base_workspace: Callable[[Any, Mapping[str, Any]], AbstractContextManager[Any]],
) -> tuple[dict[str, Any] | None, str]:
    """The base-commit record when every one of ``nodes`` fails there too.

    Unknown is never base_red: an unbuildable base, a refusal that is not a
    plain test verdict, or a node that passes or goes unreported all yield
    ``(None, reason)``, and the reason names which of those it was so the
    refusal states its cause instead of swallowing it.
    """
    if len(nodes) > MAX_BASE_RED_NODES:
        # NF-2026-02740: the base run checks out and expands a full canonical tree under
        # the stage's heavy slot; past a handful of still-red nodes the candidate is
        # refused instead of proven node by node.
        return None, f"over_max_base_red_nodes:{len(nodes)}"
    # The candidate tree's pin, so the base command is byte-identical to the rerun's.
    command = neighbour_command(nodes, serial=True, tree=_tree_root(workspace))
    # NF-2026-02604: a PROCESSING card says it is rerunning on the base (no-op off a finalizer).
    _finalizer.note_stage(_finalizer.FINALIZER_STAGE_BASE_RED_RERUN, len(nodes))
    try:
        with ExitStack() as stack:
            # Neighbour refactor Phase 0.4: the base tree is built (disk IO, no tests)
            # with the stage's heavy slot given back; it is queued for before the run.
            with host_heavy_slots.released(_workspace.MAX_VALIDATION_SECONDS):
                base = stack.enter_context(base_workspace(workspace, card))
            # Timed once the base exists: an unbuildable base reads no clock.
            started = clock()
            rows, error, verdict = _attempt(run, base, card, command, route_metadata)
            seconds = round(max(0.0, clock() - started), 3)
    except Exception as exc:  # an unbuildable base is unknown, and unknown never excuses a failure
        return None, f"base_unavailable:{type(exc).__name__}:{exc}"
    finally:
        _finalizer.note_stage("")  # the base rerun is over: its stage must not outlive it
    if not verdict:
        return None, f"base_not_a_test_verdict:{error or 'no_rows'}"
    failed, _first = _failed_tests(rows, MAX_RERUN_NODES + 1)
    green = [node for node in nodes if node not in failed] if _red(rows) else list(nodes)
    if green:
        return None, "base_green:" + ",".join(green)
    return {
        "nodes": list(nodes),
        # The commit the base run actually checked out: canonical HEAD at this run.
        "base_oid": getattr(base, "base_oid", None),
        "base_source": "canonical_head",
        "command": command,
        "duration_seconds": seconds,
        "validation": rows,
    }, ""


# NF-2026-02069: the neighbour run moves to finalization, on the same sealed
# combined tree the declared validations ran in; accept reuses a green record
# only when its own validation reuse matched that tree.
FINALIZATION_REUSE_SOURCE = "finalization"
# NF-2026-02436: a red finalization record stops the card before review_ready,
# on the route a failing declared validation of the same kind takes. The kind
# is measured from the candidate snapshot's own last attempt, never guessed.
FINALIZATION_FAILURE_PREFIX = "finalization_" + NEIGHBOUR_FAILURE_PREFIX
FINALIZATION_UNRUNNABLE_PREFIX = "finalization_neighbour_tests_unrunnable:"
FAILURE_KIND_TEST = "test_failure"  # a test verdict -> ValidationRunError (validation_failed)
FAILURE_KIND_ENVIRONMENT = "environment_blocked"  # -> ValidationEnvironmentBlocked
FAILURE_KIND_UNRUNNABLE = "unrunnable"  # no verdict at all -> WorkspaceError (finalize_failed)


def _refusal_detail(error: str) -> dict[str, Any]:
    """The JSON detail of a ``neighbour_tests_failed:`` text, ``{}`` when unparseable."""
    if not error.startswith(NEIGHBOUR_FAILURE_PREFIX):
        return {}
    try:
        detail = json.loads(error[len(NEIGHBOUR_FAILURE_PREFIX):])
    except ValueError:
        return {}
    return detail if isinstance(detail, dict) else {}


def _failure_kind(cause: BaseException | None, failed_names: Sequence[str]) -> str:
    """Name what a red neighbour run proved (NF-2026-02436).

    Only a run whose refusal (or candidate rows) names failed tests is a test
    verdict; a refusal with no named failure is ``unrunnable``, never a test
    failure, so it is not routed to ``validation_failed`` without evidence.
    """
    if isinstance(cause, _workspace.ValidationEnvironmentBlocked):
        return FAILURE_KIND_ENVIRONMENT
    if failed_names:
        return FAILURE_KIND_TEST
    return FAILURE_KIND_UNRUNNABLE


# NF-2026-02637: pytest's "no tests were collected" exit code.
ZERO_COLLECTION_EXIT = 5
ZERO_COLLECTION_RETRIED_KEY = "zero_collection_retried"


def _zero_collection_row(
    exc: BaseException | None, rows: Sequence[Mapping[str, Any]], selection: NeighbourSelection
) -> dict[str, Any] | None:
    """The red row of a non-empty selection that collected zero items, else ``None``.

    Only the first red row decides, as in :func:`_unrunnable_cause`: pytest exit 5
    with "no tests ran" or "collected 0 items" in its tail, no failed node named,
    not timed out, not an environment block. Every other case returns ``None`` and
    is never retried (NF-2026-02637).
    """
    from .validation_runner import _parse_pytest_summary_line  # the owner's parser

    if not selection.tests or isinstance(exc, _workspace.ValidationEnvironmentBlocked):
        return None
    if _failed_tests(rows)[0]:
        return None
    for row in rows:
        if row.get("returncode") == 0 and not row.get("timed_out"):
            continue
        code = row.get("returncode")
        if (
            row.get("timed_out")
            or not isinstance(code, int)
            or isinstance(code, bool)
            or code != ZERO_COLLECTION_EXIT
        ):
            return None
        # NF-2026-02692: the AppContainer lane reports a red row's text under
        # ``failure_receipt.diagnostic_tail`` while its raw tails may be empty.
        receipt = row.get("failure_receipt")
        receipt_tail = receipt.get("diagnostic_tail") if isinstance(receipt, Mapping) else None
        tail = "\n".join(
            _strip_ansi(text)
            for text in (row.get("stdout_tail"), row.get("stderr_tail"), receipt_tail)
            if isinstance(text, str) and text
        )
        if _PYTEST_FAILURE.search(tail):  # a failed node named only in the receipt
            return None
        zero = "collected 0 items" in tail or any(
            _parse_pytest_summary_line(line) == {} for line in tail.splitlines()
        )
        return dict(row) if zero else None
    return None


def _unrunnable_cause(rows: Sequence[Mapping[str, Any]], error: str) -> tuple[str, int | None]:
    """NF-2026-01025: the TAIL of a no-verdict run's output and its exit code.

    The first red row's stdout_tail then stderr_tail (ANSI stripped), else the
    refusal text; the last ``_FIRST_FAILURE_CHARS`` are kept, since the cause of
    an unrunnable run (a traceback, an import error) prints last. The exit code
    is that row's ``returncode``, ``None`` when no row recorded one.
    """
    for row in rows:
        if row.get("returncode") == 0 and not row.get("timed_out"):
            continue
        parts = [
            _strip_ansi(text)
            for text in (row.get("stdout_tail"), row.get("stderr_tail"))
            if isinstance(text, str) and text
        ]
        code = row.get("returncode")
        exit_code = code if isinstance(code, int) and not isinstance(code, bool) else None
        return ("\n".join(parts) or error)[-_FIRST_FAILURE_CHARS:], exit_code
    return error[-_FIRST_FAILURE_CHARS:], None


VALIDATION_RELAY_MISSING = "validation_relay_missing_in_candidate"


def relay_missing_in_candidate(candidate_root: Path | str | None) -> str:
    """NF-2026-01025: the relay module path a candidate tree lacks, else ``""``.

    The module is the one ``windows_private_session._VALIDATION_RELAY_ENTRY``
    imports. Only a tree that ships that module's package (``src/<package>``)
    can lack it; an unknown root or a tree without the package imports the
    installed one, so it is not refused here.
    """
    if candidate_root is None:
        return ""
    from .windows_private_session import validation_relay_module

    parts = validation_relay_module().split(".")
    relative = Path("src", *parts[:-1], parts[-1] + ".py")
    package = Path(candidate_root) / relative.parent
    if not (package / "__init__.py").is_file() or (Path(candidate_root) / relative).is_file():
        return ""
    return relative.as_posix()


def request_impact_refresh(repo_root: Path | str, lane_reason: str) -> dict[str, Any]:
    """NF-2026-02742: a stale or unavailable impact lane enqueues one whole-suite map refresh.

    ``test_impact_refresh.request_refresh`` decides (one refresh per global-invalidator
    digest and HEAD, run below every heavy slot holder) and never raises; an import failure
    is named in the reply too, so the neighbour stage never fails on its refresh.
    """
    try:
        from . import test_impact_refresh
    except Exception as exc:  # noqa: BLE001 -- the stage decides without a refresh
        return {"enqueued": False, "reason": f"refresh_import_failed:{type(exc).__name__}"}
    return test_impact_refresh.request_refresh(Path(repo_root), lane_reason)


def run_finalization_neighbours(
    repo_root: Path | str,
    candidate_changed_paths: Iterable[Any],
    card: Mapping[str, Any],
    declared_commands: Sequence[str],
    *,
    run: Callable[[Any, Mapping[str, Any], Mapping[str, Any]], list[dict[str, Any]]],
    workspace: Any,
    route_metadata: Mapping[str, Any],
    clock: Callable[[], float] = time.monotonic,
    candidate_root: Path | str | None = None,
    request_id: str | None = None,
    prior: Mapping[str, Any] | None = None,
    combined_tree: Mapping[str, Any] | None = None,
) -> dict[str, Any] | None:
    """Select and run the neighbours once in the finalization snapshot.

    ``None`` when nothing is selected. Never raises: a red, erroring or
    evidence-free run is recorded with ``passed: False``, its refusal text under
    ``error``, the failed node ids under ``failed``, the last candidate attempt's
    rows under ``validation`` and its ``failure_kind``; the caller routes it with
    :func:`finalization_neighbour_refusal` (NF-2026-02436).
    NF-2026-02740: the neighbours run without the test-impact recorder; with
    ``request_id`` this request's stale shard is discarded and ``impact_shard`` names
    ``not_recorded:post_accept_sweep``: the accepted selection is recorded off the
    critical path by the post-accept sweep (``post_accept_neighbour_sweep``).
    NF-2026-02607: ``prior`` -- the replay's finalization reuse carrying the prior
    neighbour record -- and this snapshot's ``combined_tree`` resume a red record
    (:func:`_red_resume_plan`); any doubt runs the full selection and names why
    under ``partial_reuse_declined``. A red record stores ``failed_count`` and the
    candidate digests, which a later resume requires.
    """
    candidate = list(candidate_changed_paths)  # read twice: selection and digests
    selection = select_neighbour_tests(
        repo_root, candidate, declared_commands, candidate_root=candidate_root
    )
    request_impact_refresh(repo_root, getattr(selection, "lane_reason", ""))
    if not selection.tests:
        return None
    missing = relay_missing_in_candidate(candidate_root)
    if missing:
        # NF-2026-01025: the AppContainer validation relay cannot import from this
        # tree, so no neighbour could run; refuse with that reason, never a bare
        # unrunnable record.
        refused = selection.evidence()
        reason = f"{VALIDATION_RELAY_MISSING}:{missing}"
        refused.update(
            command=neighbour_command(selection.tests, tree=_tree_root(workspace)),
            duration_seconds=0.0,
            passed=False, error=reason, failed=[], first_failure=reason,
            failure_kind=FAILURE_KIND_UNRUNNABLE, cause=VALIDATION_RELAY_MISSING,
            exit_code=None, output_tail="",
        )
        return refused
    last: dict[str, Any] = {}
    # NF-2026-02607: every candidate attempt's rows, so a red record can say whether
    # its verdict names every red node (_red_resume_basis).
    attempts: list[list[dict[str, Any]]] = []

    # NF-2026-02637: one serial retry of a zero-collection red row, decided by the
    # candidate attempt itself, so it runs in the slot _run_selection already holds.
    retry_state: dict[str, Any] = {"retried": False, "record": {}}
    # NF-2026-02637: the full selection's own command (NF-2026-02740: never recorded here).
    full_commands = {neighbour_command(selection.tests, tree=_tree_root(workspace))}

    def candidate_attempt(authority: Mapping[str, Any], meta: Mapping[str, Any]) -> list[dict[str, Any]]:
        try:
            rows = run(workspace, authority, meta)
        except BaseException as exc:
            last.update(rows=[dict(row) for row in getattr(exc, "results", None) or []], exc=exc)
            attempts.append(list(last["rows"]))
            raise
        last.update(rows=[dict(row) for row in rows], exc=None)
        attempts.append(list(last["rows"]))
        return rows

    def candidate_run(ws: Any, authority: Mapping[str, Any], meta: Mapping[str, Any]) -> Any:
        # Only the candidate snapshot's attempts decide the failure kind; a
        # base_red run on canonical HEAD is judged inside run_neighbour_tests.
        if ws is not workspace:
            return run(ws, authority, meta)
        last.clear()
        cause: BaseException | None = None
        try:
            rows = candidate_attempt(authority, meta)
        except ValidationRunError as exc:  # a red verdict raised by the runner
            rows, cause = last["rows"], exc
        # Only the full selection's own command is retried (a red-resume or partial
        # subset, and a node rerun, keep their verdict as they were).
        ran = list(authority.get("validation") or ())
        full = len(ran) == 1 and ran[0] in full_commands and not retry_state["retried"]
        zero = _zero_collection_row(cause, rows, selection) if full else None
        if zero is None:
            if cause is not None:
                raise cause
            return rows
        # The glitched attempt is not part of the verdict; the retry replaces it.
        attempts.pop()
        retry_command = neighbour_command(selection.tests, serial=True, tree=_tree_root(workspace))
        retry_state.update(
            retried=True,
            record={
                "first_exit_code": zero["returncode"],
                "command": retry_command,
                "tests": len(selection.tests),
            },
        )
        last.clear()
        return candidate_attempt(neighbour_authority(card, retry_command), meta)

    # NF-2026-02582: the candidate as this run saw it, before pytest touches the tree;
    # accept's partial reuse requires the same digests for the same request.
    candidate_digests_at_run = _recorded_candidate_digests(_tree_root(workspace), candidate)
    # NF-2026-02607: a replay resumes from the prior red record. Passed only then, so
    # a stand-in runner keeps its old signature.
    resume = {
        "red_resume": prior, "combined_tree": combined_tree,
        "request_id": request_id, "candidate_paths": candidate,
    } if prior is not None else {}
    started = clock()
    try:
        evidence = run_neighbour_tests(
            selection, card, run=candidate_run, workspace=workspace,
            route_metadata=route_metadata, clock=clock, **resume,
        )
    except Exception as exc:  # recorded, never raised here: the caller routes it
        failed = selection.evidence()
        failed["command"] = neighbour_command(selection.tests, tree=_tree_root(workspace))
        failed["duration_seconds"] = round(max(0.0, clock() - started), 3)
        failed["passed"] = False
        failed["error"] = (str(exc) or type(exc).__name__)[:NEIGHBOUR_FAILURE_DETAIL_CHARS]
        rows = list(last.get("rows") or [])
        cause = last["exc"] if last else exc
        detail = _refusal_detail(str(exc))
        names = detail.get("failed")
        failed["failed"] = (
            [str(name) for name in names][:MAX_REPORTED_FAILURES]
            if isinstance(names, list) else _failed_tests(rows)[0]
        )
        # NF-2026-02607: the uncapped red count, so a resume can tell a complete
        # ``failed`` list from a capped one; absent means unknown (never resumed).
        count = detail.get("failed_count")
        if isinstance(count, int) and not isinstance(count, bool):
            failed["failed_count"] = count
        failed["first_failure"] = str(
            detail.get("first_failure") or failed["error"]
        )[:_FIRST_FAILURE_CHARS]
        # NF-2026-02558: each charged node's first error line and why base_red did
        # not excuse it, so a reviewer tells a lane failure from a candidate one.
        failed["failure_reasons"] = _reasons_of(detail.get("failure_reasons")) or _node_reasons(
            rows, failed["failed"]
        )
        failed["base_red"] = bool(detail.get("base_red"))
        failed["base_red_refused"] = str(detail.get("base_red_refused") or "")[
            :_FIRST_FAILURE_CHARS
        ]
        # NF-2026-02757: the nodes a spent stage budget left to the post-accept sweep.
        deferred_nodes = detail.get("deferred_nodes")
        if isinstance(deferred_nodes, list):
            failed["deferred_nodes"] = [str(name) for name in deferred_nodes]
            failed["deferred_node_count"] = detail.get("deferred_node_count", len(deferred_nodes))
        failed["failure_kind"] = _failure_kind(cause, failed["failed"])
        if failed["failure_kind"] == FAILURE_KIND_ENVIRONMENT:
            failed["restriction"] = str(getattr(cause, "restriction", "") or "")
        if failed["failure_kind"] == FAILURE_KIND_UNRUNNABLE:
            tail, exit_code = _unrunnable_cause(rows, str(exc) or type(exc).__name__)
            failed["output_tail"] = tail
            failed["exit_code"] = exit_code
        if rows:
            failed["validation"] = rows
        # NF-2026-02607: the candidate this red verdict is about, so a replay of the
        # same candidate can resume from it, and what this run resumed (or why not).
        if candidate_digests_at_run is not None:
            failed[CANDIDATE_DIGESTS_KEY] = candidate_digests_at_run
        note = getattr(exc, NEIGHBOUR_RESUME_ATTR, None)
        if isinstance(note, Mapping):
            failed.update(note)
        # A resumed run executed only its subset: that is what its attempts cover.
        ran = note.get("rerun_tests") if isinstance(note, Mapping) else None
        scope = replace(selection, tests=tuple(ran)) if ran else selection
        failed[RED_RESUME_BASIS_KEY] = _red_resume_basis(scope, attempts, _tree_root(workspace))
        if request_id is not None:  # a blocked candidate leaves no shard
            discard_impact_shard(repo_root, request_id)
        return failed
    evidence["passed"] = True
    if retry_state["retried"]:
        # NF-2026-02637: a green serial retry of a zero-collection row.
        evidence[ZERO_COLLECTION_RETRIED_KEY] = dict(retry_state["record"])
    if candidate_digests_at_run is not None:  # absent means unknown: accept never reuses
        evidence[CANDIDATE_DIGESTS_KEY] = candidate_digests_at_run
    if request_id is not None:
        # NF-2026-02740: the post-accept sweep records the accepted selection instead.
        discard_impact_shard(repo_root, request_id)
        evidence[IMPACT_SHARD_KEY] = _impact_result(None, "not_recorded:post_accept_sweep")
    return evidence


def _impact_result(path: Any, reason: str | None, tests: int = 0) -> dict[str, Any]:
    return {"path": path, "reason": reason, "tests": tests}


def _impact_failure(step: str, exc: BaseException) -> dict[str, Any]:
    return _impact_result(None, f"{step}_failed:{type(exc).__name__}:{str(exc)[:200]}")


_SHARD_REPORT_FIELDS = ("stdout_tail", "stderr_tail", "stdout", "stderr", "output_tail")


def impact_shard_report(rows: Iterable[Mapping[str, Any]] | None) -> dict[str, Any] | None:
    """NF-2026-02619: the recorder's own report of where the run's shards went, if printed."""
    found: dict[str, Any] | None = None
    for row in rows or ():
        if not isinstance(row, Mapping):
            continue
        for field in _SHARD_REPORT_FIELDS:
            text = row.get(field)
            report = _impact.shard_report(text) if isinstance(text, str) and text else None
            if report is not None:
                found = report
    return found


def record_impact_shard(
    tree: str | os.PathLike[str] | None, repo_root: Path | str, *, request_id: str, task_id: str = "",
    rows: Iterable[Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    """NF-2026-02560: the recorded neighbour run in ``tree`` as ``request_id``'s shard.

    Written under ``repo_root``'s ``.aiworkhub/runtime/test_impact/shards/<request_id>/``,
    keyed by the candidate tree digest (:func:`test_impact_recorder.write_request_shard`).
    NF-2026-02619: ``rows`` are the recorded run's validation rows; the recorder's report
    line in them says where the worker shards went (a read-only tree sends them to the
    run's temp). Never raises: any failure is the returned ``reason`` and no shard is left.
    """
    if tree is None:
        return _impact_result(None, "no_candidate_tree")
    try:
        from . import test_impact_recorder as _recorder  # imports pytest: only when used

        return _recorder.write_request_shard(
            Path(tree), Path(repo_root), request_id=request_id, task_id=task_id,
            report=impact_shard_report(rows),
        ).to_json()
    except Exception as exc:  # noqa: BLE001 -- a failed recorder never fails finalization
        discard_impact_shard(repo_root, request_id)
        return _impact_failure("record", exc)


def merge_accepted_impact_shard(repo_root: Path | str, request_id: str) -> dict[str, Any]:
    """NF-2026-02560: merge the accepted request's shard into the canonical map.

    Called once the accept landed; replaces only the rows the shard recorded, and only
    when the accepted tree still holds every recorded digest. Never raises: a refusal
    or failure leaves ``map.json`` byte-identical and is the returned ``reason``.
    """
    try:
        from . import test_impact_recorder as _recorder

        return _recorder.merge_request_shard(Path(repo_root), request_id).to_json()
    except Exception as exc:  # noqa: BLE001 -- a failed merge never fails the accept
        return _impact_failure("merge", exc)


def discard_impact_shard(repo_root: Path | str, request_id: str) -> dict[str, Any]:
    """NF-2026-02560: delete a rejected, blocked or superseded request's shard; never raises."""
    try:
        from . import test_impact_recorder as _recorder

        removed = _recorder.discard_request_shard(Path(repo_root), request_id)
    except Exception as exc:  # noqa: BLE001
        return _impact_failure("discard", exc)
    return _impact_result(None, None if removed else "no_request_shard")


def red_neighbour_view(recorded: Any) -> dict[str, Any] | None:
    """NF-2026-02436: the named view of a red neighbour record, else ``None``.

    Only ``passed is False`` is red; a green, absent or malformed record is not.
    A record written before ``failed`` was stored falls back to its refusal text.
    """
    if not isinstance(recorded, Mapping) or recorded.get("passed") is not False:
        return None
    error = str(recorded.get("error") or "")
    detail = _refusal_detail(error)
    names = recorded.get("failed")
    if not isinstance(names, list):
        names = detail.get("failed")
    selected = recorded.get("selected")
    return {
        "selected": [str(test) for test in selected] if isinstance(selected, list) else [],
        "failed": (
            [str(name) for name in names][:MAX_REPORTED_FAILURES]
            if isinstance(names, list) else []
        ),
        "failure_kind": str(recorded.get("failure_kind") or ""),
        "first_failure": str(
            recorded.get("first_failure") or detail.get("first_failure") or error
        )[:_FIRST_FAILURE_CHARS],
        # NF-2026-02558: why each node was charged, and why base_red did not excuse it.
        "failure_reasons": _reasons_of(
            recorded.get("failure_reasons") or detail.get("failure_reasons")
        ),
        "base_red": bool(recorded.get("base_red") or detail.get("base_red")),
        "base_red_refused": str(
            recorded.get("base_red_refused") or detail.get("base_red_refused") or ""
        )[:_FIRST_FAILURE_CHARS],
    }


def _view_detail(view: Mapping[str, Any], **extra: Any) -> str:
    named: dict[str, Any] = {}
    if view.get("failure_reasons"):
        named["failure_reasons"] = dict(view["failure_reasons"])
    if view.get("base_red_refused"):
        named["base_red"] = bool(view.get("base_red"))
        named["base_red_refused"] = str(view["base_red_refused"])
    # NF-2026-02574: the error text is later stored as ``str(exc)[:500]``, which keeps
    # only the head. The short cause fields therefore come FIRST and the (possibly
    # ~1400-path) test list LAST; JSON consumers do not depend on key order.
    head = {key: extra[key] for key in _DETAIL_HEAD_KEYS if key in extra}
    detail: dict[str, Any] = {
        **head,
        "first_failure": str(view["first_failure"]), "failed": list(view["failed"]),
        **named,
        **{key: value for key, value in extra.items() if key not in head},
        "tests": list(view["selected"]),
    }
    return _fit_detail(detail)


def finalization_neighbour_refusal(
    recorded: Any, validations: Sequence[Mapping[str, Any]]
) -> WorkspaceError | None:
    """The error a red finalization record finalizes with, ``None`` when it is not red.

    A test verdict is a ``ValidationRunError`` (``validation_failed``, the
    declared-validation failure route), an environment block a
    ``ValidationEnvironmentBlocked`` (as a declared one), and a run with no
    verdict a plain ``WorkspaceError`` (``finalize_failed``). The rows are the
    declared ``validations`` then the neighbour run's own, stamped
    ``finalization_neighbour``, whose digests name the failed tests.
    """
    view = red_neighbour_view(recorded)
    if view is None:
        return None
    rows = [dict(row) for row in validations] + [
        {**dict(row), "finalization_neighbour": True}
        for row in recorded.get("validation") or ()
        if isinstance(row, Mapping)
    ]
    text = _view_detail(view, failure_kind=view["failure_kind"])
    error: WorkspaceError
    if view["failure_kind"] == FAILURE_KIND_TEST:
        error = ValidationRunError(
            "validation_failed:" + FINALIZATION_FAILURE_PREFIX + text, rows
        )
    elif view["failure_kind"] == FAILURE_KIND_ENVIRONMENT:
        error = _workspace.ValidationEnvironmentBlocked(
            "validation_environment_blocked:" + FINALIZATION_FAILURE_PREFIX + text, rows,
            restriction=str(recorded.get("restriction") or "") or "finalization_neighbour_tests",
        )
    else:
        # NF-2026-01025: no verdict still names its cause -- the named refusal reason,
        # the exit code, the exact neighbour command and the tail of what it printed.
        cause = {
            key: recorded.get(key)
            for key in ("cause", "exit_code", "command", "output_tail")
            if recorded.get(key) not in (None, "")
        }
        error = WorkspaceError(
            FINALIZATION_UNRUNNABLE_PREFIX
            + _view_detail(view, failure_kind=view["failure_kind"], **cause)
        )
        # NF-2026-02488: the finalizer persists ``getattr(exc, "results", None)`` as the
        # attempt's validation rows; carry them so the cause is not lost with the error text.
        error.results = rows  # type: ignore[attr-defined]
    # NF-2026-02471: the error text is cut at ~500 chars by the store; the full record
    # (cause, exit_code, full command, output_tail, rows, selected tests) rides on the
    # refusal so the finalizer persists it uncut into the attempt artifact.
    error.neighbour_record = dict(recorded)  # type: ignore[attr-defined]
    return error


def _matched_finalization_record(
    finalizer_reuse: Mapping[str, Any] | None,
    union_reuse: Mapping[str, Any] | None,
    selection: NeighbourSelection,
) -> Mapping[str, Any] | None:
    """The finalizer's neighbour record for this exact tree and selection, else ``None``.

    Needs all of: a non-empty accept-time selection; the accept's union
    validation having reused this exact finalizer record (same snapshot, no
    accept-union run of its own -- which a manager correction already rules
    out, since it yields no finalizer record); and a recorded selection equal
    to ``selection.tests``. Green or red is the caller's question.
    """
    if not selection.tests:
        return None
    if not isinstance(finalizer_reuse, Mapping) or not isinstance(union_reuse, Mapping):
        return None
    snapshot = finalizer_reuse.get("full_validation_snapshot")
    if (
        not isinstance(snapshot, Mapping)
        or union_reuse.get("full_validation_snapshot") != snapshot
        or union_reuse.get("reused_from") != finalizer_reuse.get("reused_from")
    ):
        return None
    recorded = snapshot.get("neighbour_tests")
    if (
        not isinstance(recorded, Mapping)
        or recorded.get("selected") != list(selection.tests)
    ):
        return None
    # NF-2026-02062: a HEAD that moved (or whose movement is unknown) leaves the
    # exact-HEAD guarantee behind; the neighbours' own files must then sit inside
    # the validation closure the matched digest covered.  An exact-HEAD receipt
    # reports ``head_moved`` False, and a receipt-less union record is exact-HEAD.
    receipt = union_reuse.get("tree_identity_receipt")
    if (
        isinstance(receipt, Mapping)
        and receipt.get("head_moved") is not False
        and recorded.get("closure_covers_selected") is not True
    ):
        return None
    return recorded


def reused_finalization_neighbours(
    finalizer_reuse: Mapping[str, Any] | None,
    union_reuse: Mapping[str, Any] | None,
    selection: NeighbourSelection,
) -> dict[str, Any] | None:
    """The finalizer's green neighbour evidence when accept may reuse it, else ``None``.

    Reuse needs :func:`_matched_finalization_record` and recorded ``passed is True``.
    """
    recorded = _matched_finalization_record(finalizer_reuse, union_reuse, selection)
    if recorded is None or recorded.get("passed") is not True:
        return None
    return {**dict(recorded), "reused_from": FINALIZATION_REUSE_SOURCE}


def refuse_recorded_red_neighbours(
    finalizer_reuse: Mapping[str, Any] | None,
    union_reuse: Mapping[str, Any] | None,
    selection: NeighbourSelection,
) -> None:
    """NF-2026-02436: refuse from a red finalization record on this exact tree.

    The same gate as reuse (:func:`_matched_finalization_record`), so the known
    failure is not re-run in full; a different tree identity, selection or a
    moved HEAD the closure does not cover runs the neighbours again. Only a
    recorded test verdict refuses: an unrunnable or environment-blocked record
    (or a legacy record naming no failed test) proved nothing about the tree,
    so accept re-runs the neighbours as before.
    """
    view = red_neighbour_view(
        _matched_finalization_record(finalizer_reuse, union_reuse, selection)
    )
    if view is None:
        return
    kind = view["failure_kind"]
    if kind != FAILURE_KIND_TEST and (kind or not view["failed"]):
        return
    raise WorkspaceError(
        NEIGHBOUR_FAILURE_PREFIX + _view_detail(view, reused_from=FINALIZATION_REUSE_SOURCE)
    )


# NF-2026-02582: every accept re-ran the whole selection (784/1328/1097/475 s) although
# the finalizer had run it green, because canonical moves between finalization and
# accept and the exact match above is all-or-nothing. Partial reuse diffs the
# finalization snapshot's base against the accept union's base (plus both uncommitted
# canonical overlays) and re-runs only the selected tests whose input closure -- the
# test file, its conftest chain and the repository modules they import -- touches a
# changed path, plus tests new to the accept selection; the rest keep the green verdict.
PARTIAL_REUSE_SOURCE = "finalization_partial"
PARTIAL_REUSE_DECLINED_KEY = "partial_reuse_declined"
# The finalization record's content digest of every candidate path in the tree it ran
# on; a candidate that changed under the same request_id is never reused.
CANDIDATE_DIGESTS_KEY = "candidate_digests"
# A change to any of these alters how every test collects: nothing is reused.
_PARTIAL_CONFIG_NAMES = frozenset({"conftest.py", *_PYTEST_CONFIG_FILES})
# Bounded work: above this many changed paths (or closure rows, or candidate paths)
# nothing is computed (full run).
MAX_PARTIAL_CHANGED_PATHS = 2000
_PARTIAL_GIT_TIMEOUT_SECONDS = 120
_PARTIAL_REPORTED_PATHS = 50
# A full sha1 or sha256 object id; anything else never reaches git's argv.
_FULL_OID = re.compile(r"[0-9a-f]{40}(?:[0-9a-f]{24})?")
# Windows paths compare case-insensitively; a module flag so both contracts are testable.
_CASEFOLD_PATHS = is_windows()


class _PartialReuseDeclined(Exception):
    """Partial reuse is not sound here; the message names the cause (full run)."""


def _canonical_path(path: Any) -> str | None:
    """``path`` as a repo-relative posix path, ``None`` when it is not canonical.

    After the backslash swap the path must already equal its own
    ``posixpath.normpath`` (no ``./``, ``//``, ``..`` segment or trailing slash),
    be relative, not start with ``..`` and carry no drive letter.
    """
    if isinstance(path, os.PathLike):
        path = os.fspath(path)
    if not isinstance(path, str) or not path:
        return None
    swapped = path.replace("\\", "/")
    normal = posixpath.normpath(swapped)
    if (
        normal != swapped
        or normal == "."
        or normal.startswith("/")
        or normal.startswith("..")
        or (len(normal) > 1 and normal[1] == ":")
    ):
        return None
    return normal


def _path_key(path: str) -> str:
    """The comparison key of a canonical path: casefolded on Windows."""
    return path.casefold() if _CASEFOLD_PATHS else path


def _node_key(entry: Any) -> str | None:
    """A test entry's key: its canonical file part's key, the node suffix kept as is."""
    if not isinstance(entry, str):
        return None
    file, sep, node = entry.partition("::")
    canonical = _canonical_path(file)
    return None if canonical is None else _path_key(canonical) + sep + node


def _file_key(key: str) -> str:
    return key.split("::", 1)[0]


def _green_finalization_record(
    finalization_reuse: Mapping[str, Any] | None, request_id: str | None
) -> tuple[Mapping[str, Any], Mapping[str, Any]]:
    """This request's finalization snapshot and its green neighbour record, else declined."""
    snapshot = (
        finalization_reuse.get("full_validation_snapshot")
        if isinstance(finalization_reuse, Mapping) else None
    )
    recorded = snapshot.get("neighbour_tests") if isinstance(snapshot, Mapping) else None
    if (
        not isinstance(recorded, Mapping)
        or recorded.get("passed") is not True
        or not isinstance(recorded.get("selected"), list)
    ):
        raise _PartialReuseDeclined("no_green_finalization_record")
    if not request_id or snapshot.get("request_id") != request_id:
        raise _PartialReuseDeclined("finalization_record_of_another_request")
    return snapshot, recorded


def _proven_keys(recorded: Mapping[str, Any]) -> set[str]:
    """The keys of the tests the green record selected (and so ran)."""
    keys: set[str] = set()
    for entry in recorded["selected"]:
        key = _node_key(entry)
        if key is None:
            raise _PartialReuseDeclined("finalization_record_unreadable:non_canonical_entry")
        keys.add(key)
    return keys


# A neighbour record's lists of selected files it did not prove green.
_UNPROVEN_KEYS = ("unexecuted", "unexecuted_unknown", "skipped_neighbours", ENV_SKIPPED_KEY)


def _unproven_files(recorded: Mapping[str, Any]) -> set[str]:
    """File keys the green record did not prove green: unexecuted, skipped or base-red."""
    files: set[str] = set()
    entries: list[Any] = []
    for key in _UNPROVEN_KEYS:
        value = recorded.get(key)
        if value is not None and not isinstance(value, list):
            raise _PartialReuseDeclined(f"finalization_record_unreadable:{key}")
        entries.extend(value or ())
    base_red = recorded.get("base_red")
    if base_red:
        nodes = base_red.get("nodes") if isinstance(base_red, Mapping) else None
        if not isinstance(nodes, list):
            raise _PartialReuseDeclined("finalization_record_unreadable:base_red")
        entries.extend(nodes)
    for entry in entries:
        path: Any = None
        if isinstance(entry, str):
            path = entry
        elif isinstance(entry, Mapping):
            path = entry.get("test") or skip_location_path(str(entry.get("location") or ""))
        if not isinstance(path, str) or not path:
            raise _PartialReuseDeclined("finalization_record_unreadable:unproven_entry")
        key = _node_key(path)
        if key is None:
            raise _PartialReuseDeclined("finalization_record_unreadable:non_canonical_entry")
        files.add(_file_key(key))
    return files


# NF-2026-02607: a validation-only replay / finalization retry of the same candidate
# re-ran the whole selection (1600 tests, ~46 min) when 3 nodes were red. It now
# resumes from the prior red record: only the failed nodes plus the tests whose
# inputs changed since that record re-run; any doubt runs the full selection.
RED_RESUME_SOURCE = "finalization_red_resume"
# The attribute a red run's exception carries its resume fields on, so the red
# record still names what it resumed (or why it did not).
NEIGHBOUR_RESUME_ATTR = "neighbour_resume"
# A red record's own account of what a resume may trust (:func:`_red_resume_basis`).
RED_RESUME_BASIS_KEY = "resume_basis"


def prior_neighbour_reuse(reuse: Mapping[str, Any] | None) -> Mapping[str, Any] | None:
    """NF-2026-02607: ``reuse`` when its finalization snapshot carries a neighbour record.

    The record is looked up in the same ``reuse`` mapping the declared-validation
    proven rows come from; ``None`` when there is none to resume from.
    """
    snapshot = reuse.get("full_validation_snapshot") if isinstance(reuse, Mapping) else None
    recorded = snapshot.get("neighbour_tests") if isinstance(snapshot, Mapping) else None
    return reuse if isinstance(recorded, Mapping) else None


def _red_finalization_record(
    prior: Mapping[str, Any] | None, request_id: str | None
) -> tuple[Mapping[str, Any], Mapping[str, Any], list[str]]:
    """This request's prior snapshot, its red neighbour record and every failed node.

    Declined unless the record is a test verdict (never unrunnable or
    environment-blocked) whose ``failed`` list is complete -- its stored
    ``failed_count`` equals the list's length, so the reporting cap dropped
    nothing -- every node parses, and no recorded row timed out.
    """
    snapshot = prior.get("full_validation_snapshot") if isinstance(prior, Mapping) else None
    recorded = snapshot.get("neighbour_tests") if isinstance(snapshot, Mapping) else None
    if not isinstance(recorded, Mapping):
        raise _PartialReuseDeclined("no_prior_neighbour_record")
    if recorded.get("passed") is not False:
        raise _PartialReuseDeclined("prior_record_not_red")
    if not isinstance(recorded.get("selected"), list):
        raise _PartialReuseDeclined("finalization_record_unreadable:selected")
    if not request_id or snapshot.get("request_id") != request_id:
        raise _PartialReuseDeclined("finalization_record_of_another_request")
    kind = recorded.get("failure_kind")
    if kind != FAILURE_KIND_TEST:
        raise _PartialReuseDeclined(f"prior_red_not_a_test_verdict:{kind or 'unknown'}")
    names = recorded.get("failed")
    if not isinstance(names, list) or not names:
        raise _PartialReuseDeclined("prior_red_names_no_failed_node")
    count = recorded.get("failed_count")
    if not isinstance(count, int) or isinstance(count, bool):
        raise _PartialReuseDeclined("prior_red_failed_count_missing")
    failed: list[str] = []
    for name in names:
        if not isinstance(name, str) or not _NODE_ID.fullmatch(name) or name.endswith("..."):
            raise _PartialReuseDeclined(f"failed_node_unparseable:{str(name)[:200]}")
        if name not in failed:
            failed.append(name)
    if count != len(failed):
        raise _PartialReuseDeclined(f"prior_red_failed_truncated:{len(failed)}/{count}")
    rows = recorded.get("validation")
    if not isinstance(rows, list) or not rows or not all(isinstance(row, Mapping) for row in rows):
        raise _PartialReuseDeclined("prior_red_rows_missing")
    if any(row.get("timed_out") for row in rows):
        raise _PartialReuseDeclined("prior_red_timed_out")
    basis = recorded.get(RED_RESUME_BASIS_KEY)
    if not isinstance(basis, Mapping) or basis.get("complete") is not True:
        # A legacy record, or a run some attempt of which timed out or reported
        # fewer failed nodes than its pytest totals: an unnamed node may be red.
        raise _PartialReuseDeclined("prior_red_incomplete")
    # The files the red run never proved green are unproven, as in a green record.
    unproven = {key: basis[key] for key in _UNPROVEN_KEYS if key in basis}
    return snapshot, {**recorded, **unproven}, failed


def _red_resume_basis(
    selection: NeighbourSelection,
    attempts: Sequence[Sequence[Mapping[str, Any]]],
    tree: str | None,
) -> dict[str, Any]:
    """NF-2026-02607: what a later resume may trust of a red finalization run.

    ``complete`` only when every candidate attempt returned rows, none timed out, and
    each red attempt's parsed failed nodes number exactly its pytest red totals -- so
    a node the record does not name as failed really ran green. The first (full)
    attempt's unexecuted and environment-skipped files are kept too
    (:func:`_with_unexecuted`); a resume re-runs those whole.
    """
    complete = bool(attempts)
    for rows in attempts:
        if not rows or any(row.get("timed_out") for row in rows):
            complete = False
            break
        if _red(rows):
            totals = _red_totals(rows)
            if totals is None or totals != len(_failed_tests(rows, MAX_RERUN_NODES + 1)[0]):
                complete = False
                break
    basis: dict[str, Any] = {"complete": complete}
    if complete:
        scanned = _with_unexecuted({}, selection, attempts[0], tree)
        basis.update({key: scanned[key] for key in _UNPROVEN_KEYS if key in scanned})
    return basis


def _node_outside_selection(nodes: Iterable[str], tests: Iterable[str]) -> str:
    """The first of ``nodes`` that is no selected test nor a node of one, else ``""``."""
    selected = set(tests)
    for node in nodes:
        if not (
            _NODE_ID.fullmatch(node)
            and (node in selected or node.split("::", 1)[0] in selected)
        ):
            return node
    return ""


def candidate_digests(tree: Path | str | None, paths: Iterable[Any]) -> dict[str, str]:
    """Each candidate path's sha256 in ``tree`` (``deleted`` when absent).

    Raises :class:`_PartialReuseDeclined` when the tree is unknown, the paths are
    over ``MAX_PARTIAL_CHANGED_PATHS``, none, non-canonical, or one is not a regular
    file: an unknown candidate is never comparable.
    """
    from .process_launcher_validation import _file_sha256_or_deleted

    if tree is None or not str(tree):
        raise _PartialReuseDeclined("candidate_delta_unknown:tree")
    listed = list(islice(paths, MAX_PARTIAL_CHANGED_PATHS + 1))
    if len(listed) > MAX_PARTIAL_CHANGED_PATHS:
        raise _PartialReuseDeclined(
            f"candidate_delta_unknown:over_limit:{MAX_PARTIAL_CHANGED_PATHS}"
        )
    digests: dict[str, str] = {}
    for raw in listed:
        path = _canonical_path(raw)
        if path is None:
            raise _PartialReuseDeclined(f"non_canonical_path:{raw}")
        try:
            digests[path] = _file_sha256_or_deleted(Path(tree) / path)
        except Exception as exc:  # unknown is never reusable
            raise _PartialReuseDeclined(
                f"candidate_delta_unknown:{path}:{type(exc).__name__}"
            ) from exc
    if not digests:
        raise _PartialReuseDeclined("candidate_delta_unknown:empty")
    return digests


def _recorded_candidate_digests(
    tree: Path | str | None, paths: Iterable[Any]
) -> dict[str, str] | None:
    """:func:`candidate_digests` for the finalization record; ``None`` when unknown."""
    try:
        return candidate_digests(tree, paths)
    except _PartialReuseDeclined:
        return None


# NF-2026-02717: an accept carrying a manager correction re-ran the whole selection
# (2076 s of a 2237 s accept for a one-line correction) because the green record was
# never handed to the neighbour stage and any candidate digest change declined. Now the
# corrected paths count as changed since finalization and only the tests whose inputs
# they reach re-run; the receipt names them, each re-run's reason and the reused record.
CORRECTED_PATHS_KEY = "corrected_paths"
RERUN_TEST_REASONS_KEY = "rerun_test_reasons"
REUSED_RECORD_KEY = "reused_record"


def _require_same_candidate(
    recorded: Mapping[str, Any],
    tree: Path,
    candidate_paths: Iterable[Any] | None,
    corrected_paths: Iterable[Any] | None = None,
) -> list[str]:
    """Declined unless the accept-time candidate equals the one finalization ran.

    A manager correction between finalization and accept changes the candidate under
    the same request_id; its changed-path set and per-path digests must match, and a
    missing record on either side declines. NF-2026-02717: given ``corrected_paths``
    (the correction's paths), a candidate path may differ when the correction names
    it; every corrected path is returned to count as changed since finalization. A
    differing path the correction does not name still declines. Without a correction
    the result is ``[]``.
    """
    finalization = recorded.get(CANDIDATE_DIGESTS_KEY)
    if not isinstance(finalization, Mapping) or not finalization:
        raise _PartialReuseDeclined("candidate_delta_changed:finalization_digests_missing")
    if candidate_paths is None:
        raise _PartialReuseDeclined("candidate_delta_changed:accept_paths_missing")
    try:
        accept = candidate_digests(tree, candidate_paths)
    except _PartialReuseDeclined as exc:
        raise _PartialReuseDeclined(f"candidate_delta_changed:accept_unknown:{exc}") from exc
    expected: dict[str, str] = {}
    for path, digest in finalization.items():
        canonical = _canonical_path(path)
        if canonical is None:
            raise _PartialReuseDeclined("finalization_record_unreadable:non_canonical_entry")
        if not isinstance(digest, str) or not digest:
            raise _PartialReuseDeclined("finalization_record_unreadable:candidate_digests")
        expected[_path_key(canonical)] = digest
    current = {_path_key(path): digest for path, digest in accept.items()}
    if corrected_paths is None:
        if expected != current:
            raise _PartialReuseDeclined("candidate_delta_changed")
        return []
    declared: dict[str, str] = {}
    for raw in islice(corrected_paths, MAX_PARTIAL_CHANGED_PATHS + 1):
        path = _canonical_path(raw)
        if path is None:
            raise _PartialReuseDeclined(f"candidate_delta_changed:correction_unreadable:{raw}")
        declared.setdefault(_path_key(path), path)
    if len(declared) > MAX_PARTIAL_CHANGED_PATHS:
        raise _PartialReuseDeclined(
            f"candidate_delta_changed:correction_over_limit:{MAX_PARTIAL_CHANGED_PATHS}"
        )
    for key in sorted(set(expected) | set(current)):
        if expected.get(key) != current.get(key) and key not in declared:
            raise _PartialReuseDeclined(f"candidate_delta_changed:outside_correction:{key}")
    return sorted(declared.values())


def _resolved_commit(repo: Path, oid: Any, side: str) -> str:
    if not isinstance(oid, str) or not oid:
        raise _PartialReuseDeclined(f"base_oid_missing:{side}")
    if not _FULL_OID.fullmatch(oid):
        raise _PartialReuseDeclined(f"base_oid_unresolvable:{side}")
    try:
        result = _workspace._run(
            ["git", "rev-parse", "--verify", "--quiet", oid + "^{commit}"],
            cwd=repo, timeout=_PARTIAL_GIT_TIMEOUT_SECONDS, phase="neighbour_partial_reuse",
        )
    except Exception as exc:  # unknown is never reusable
        raise _PartialReuseDeclined(f"base_oid_unresolvable:{side}:{type(exc).__name__}") from exc
    resolved = str(result.stdout or "").strip()
    if result.returncode != 0 or not _FULL_OID.fullmatch(resolved):
        raise _PartialReuseDeclined(f"base_oid_unresolvable:{side}")
    return resolved


def _delta_paths(combined_tree: Any, side: str) -> list[str]:
    paths = (
        combined_tree.get("canonical_delta_paths") if isinstance(combined_tree, Mapping) else None
    )
    if not isinstance(paths, list) or not all(isinstance(path, str) for path in paths):
        raise _PartialReuseDeclined(f"canonical_delta_unknown:{side}")
    return paths


def _changed_since_finalization(
    repo: Path,
    finalization_oid: str,
    accept_oid: str,
    deltas: Iterable[str],
    tree: Path,
) -> frozenset[str]:
    """Every path (canonical form) that may differ between the finalization and accept trees.

    Declined when a path is non-canonical or cannot be mapped to test inputs: a
    pytest config file or ``conftest.py``, a non-``.py`` file, or one absent from
    the accept tree (an absolute import of a deleted module would silently leave
    every closure).
    """
    changed: set[str] = set()
    deleted: set[str] = set()

    def note(raw: str, *, removed: bool = False) -> None:
        path = _canonical_path(raw)
        if path is None:
            raise _PartialReuseDeclined(f"non_canonical_path:{raw}")
        changed.add(path)
        if removed:
            deleted.add(path)

    for raw in deltas:
        note(raw)
    if finalization_oid != accept_oid:
        try:
            result = _workspace._run(
                ["git", "diff", "--name-status", "-z", "--no-renames",
                 finalization_oid, accept_oid],
                cwd=repo, timeout=_PARTIAL_GIT_TIMEOUT_SECONDS, phase="neighbour_partial_reuse",
            )
        except Exception as exc:
            raise _PartialReuseDeclined(f"base_diff_failed:{type(exc).__name__}") from exc
        tokens = [token for token in str(result.stdout or "").split("\x00") if token]
        if result.returncode != 0 or len(tokens) % 2:
            raise _PartialReuseDeclined("base_diff_failed")
        if len(tokens) // 2 > MAX_PARTIAL_CHANGED_PATHS:
            raise _PartialReuseDeclined(
                f"changed_paths_over_limit:{len(tokens) // 2}>{MAX_PARTIAL_CHANGED_PATHS}"
            )
        for status, raw in zip(tokens[::2], tokens[1::2]):
            note(raw, removed=status.startswith("D"))
    if len(changed) > MAX_PARTIAL_CHANGED_PATHS:
        raise _PartialReuseDeclined(
            f"changed_paths_over_limit:{len(changed)}>{MAX_PARTIAL_CHANGED_PATHS}"
        )
    ordered = sorted(changed)
    config_keys = {_path_key(name) for name in _PARTIAL_CONFIG_NAMES}
    for path in ordered:
        if _path_key(path.rsplit("/", 1)[-1]) in config_keys:
            raise _PartialReuseDeclined(f"config_changed:{path}")
    for path in ordered:
        if not _path_key(path).endswith(".py"):
            raise _PartialReuseDeclined(f"unmapped_path:{path}")
        if path in deleted or not (tree / path).is_file():
            raise _PartialReuseDeclined(f"deleted_path:{path}")
    return frozenset(ordered)


def _test_input_closure(tree: Path, test_file: str) -> frozenset[str]:
    """The test file, its conftest chain, the repo modules they import and their packages.

    A fixpoint: every package ``__init__.py`` of a closure row joins the closure and
    its own imports are resolved in turn, until nothing new is added; more than
    ``MAX_PARTIAL_CHANGED_PATHS`` rows decline (``closure_over_limit``).
    """
    from .python_import_closure import resolve_local_python_imports
    from .validation_skip_audit import conftest_chain

    if not (tree / test_file).is_file():
        raise _PartialReuseDeclined(f"closure_unavailable:{test_file}:missing")
    closure: set[str] = set()
    pending = [test_file, *(path for path in conftest_chain(test_file) if (tree / path).is_file())]
    while pending:
        try:
            rows = resolve_local_python_imports(tree, pending)
        except Exception as exc:  # an unresolvable closure is unknown, never "untouched"
            raise _PartialReuseDeclined(
                f"closure_unavailable:{test_file}:{type(exc).__name__}"
            ) from exc
        for row in (*pending, *rows):
            path = _canonical_path(str(row))
            if path is None:
                raise _PartialReuseDeclined(f"closure_unavailable:{test_file}:non_canonical")
            closure.add(path)
        packages: set[str] = set()
        for row in closure:
            parts = row.split("/")[:-1]
            for depth in range(1, len(parts) + 1):
                init = "/".join((*parts[:depth], "__init__.py"))
                if init not in closure and (tree / init).is_file():
                    packages.add(init)
        size = len(closure) + len(packages)
        if size > MAX_PARTIAL_CHANGED_PATHS:
            raise _PartialReuseDeclined(
                f"closure_over_limit:{test_file}:{size}>{MAX_PARTIAL_CHANGED_PATHS}"
            )
        closure |= packages
        pending = sorted(packages)
    return frozenset(closure)


def _partial_reuse_plan(
    selection: NeighbourSelection,
    finalization_reuse: Mapping[str, Any] | None,
    combined_tree: Mapping[str, Any],
    *,
    workspace: Any,
    request_id: str | None,
    candidate_paths: Iterable[Any] | None = None,
    corrected_paths: Iterable[Any] | None = None,
) -> dict[str, Any]:
    """Which selected tests re-run and which reuse the finalization verdict.

    Raises :class:`_PartialReuseDeclined` (a full run) on any doubt, including a
    candidate that differs from the one finalization ran outside ``corrected_paths``
    (NF-2026-02717: a manager correction's paths, which count as changed). Tests
    whose inputs are not import-derived re-run once any path changed -- the
    invariant, contract-gate and contract-tier tiers always, the referencing and
    reach tiers when their closure or text touches a change (NF-2026-02667) -- as
    does anything new or unproven.
    """
    snapshot, recorded = _green_finalization_record(finalization_reuse, request_id)
    return _input_reuse_plan(
        selection, snapshot, recorded, combined_tree,
        workspace=workspace, candidate_paths=candidate_paths,
        corrected_paths=corrected_paths,
    )


def _red_resume_plan(
    selection: NeighbourSelection,
    prior: Mapping[str, Any] | None,
    combined_tree: Mapping[str, Any] | None,
    *,
    workspace: Any,
    request_id: str | None,
    candidate_paths: Iterable[Any] | None = None,
) -> dict[str, Any]:
    """NF-2026-02607: resume a finalization neighbour stage from its prior red record.

    The same input-digest plan as :func:`_partial_reuse_plan`, on a red record that
    named every failed node (:func:`_red_finalization_record`): the previously failed
    nodes re-run, plus every test whose inputs changed since that record, plus
    anything new or unproven; the record's other nodes keep their green verdict.
    Any doubt raises :class:`_PartialReuseDeclined` (a full run).
    """
    snapshot, recorded, failed = _red_finalization_record(prior, request_id)
    outside = _node_outside_selection(failed, selection.tests)
    if outside:
        raise _PartialReuseDeclined(f"failed_node_outside_selection:{outside}")
    plan = _input_reuse_plan(
        selection, snapshot, recorded, combined_tree,
        workspace=workspace, candidate_paths=candidate_paths, failed=failed,
        sides=("prior_red", "finalization"),
    )
    plan.update(source=RED_RESUME_SOURCE, resumed_failed=list(failed))
    return plan


# NF-2026-02667: why each selected test re-ran (first match wins), published as
# ``rerun_reasons`` -- measured: green high-risk accepts re-ran 267/267 and 259/259.
RERUN_REASON_FORCED = "forced"  # suffixed ":<tier>"
RERUN_REASON_NOT_PROVEN = "not_proven"
RERUN_REASON_UNPROVEN = "unproven"
RERUN_REASON_CLOSURE = "closure_intersects_changed"
RERUN_REASON_TEXT = "text_names_changed"
RERUN_REASON_TEXT_UNKNOWN = "text_unreadable"
RERUN_REASON_TREE_SCAN = "text_scans_tree"
RERUN_REASON_DYNAMIC_LOAD = "text_loads_dynamically"
RERUN_REASON_CHARGED = "charged_red"
RERUN_REASONS_KEY = "rerun_reasons"
_RERUN_REASON_PATHS = 5
# Tiers with no import-derived inputs (repo-wide invariants, pinned contracts): any
# changed path re-runs them. NF-2026-02777: so does a structural reference (a test that
# binds a changed module's ``<STEM>_MAX_LINES`` size ratchet).
_ALWAYS_FORCED_TIERS = ("invariant", "contract_gate", "contract_tier", "structural_reference")
# Tiers chosen by text or reach of the candidate, whose bytes equal finalization's
# (``_require_same_candidate``): they re-run when their import closure or their own
# text touches a changed path, or when that text cannot be proven not to.
_TEXT_FORCED_TIERS = ("referencing", "reach", "reach_folded")
# A test that lists or walks a tree may read a changed file it never names.
_TREE_SCAN_MARKERS = ("glob(", "walk(", "iterdir(", "scandir(", "listdir(")
# A test that loads a module by path or name, or runs another interpreter, executes
# imports its static closure never shows (a loaded candidate importing a changed module).
_DYNAMIC_LOAD_MARKERS = (
    "spec_from_file_location", "spec_from_loader", "exec_module", "load_module",
    "run_path", "run_module", "runpy", "import_module", "__import__", "iter_modules",
    "walk_packages", "subprocess", "sys.executable", "exec(", "compile(",
)


def _tier_files(selection: NeighbourSelection, tiers: Sequence[str]) -> dict[str, str]:
    """The file key of every entry of ``tiers`` in ``selection`` -> its first tier."""
    files: dict[str, str] = {}
    for tier in tiers:
        for entry in getattr(selection, tier):
            key = _node_key(entry)
            if key is None:
                raise _PartialReuseDeclined(f"non_canonical_path:{entry}")
            files.setdefault(_file_key(key), tier)
    return files


def _changed_needles(changed: Iterable[str]) -> tuple[str, ...]:
    """Each changed path, its basename and module stem, casefolded: what text names it by."""
    needles: set[str] = set()
    for path in changed:
        name = path.rsplit("/", 1)[-1]
        needles.update((path.casefold(), name.casefold(), name.casefold().removesuffix(".py")))
    needles.discard("")
    return tuple(sorted(needles))


def _text_rerun_reason(tree: Path, file: str, needles: Sequence[str]) -> str:
    """``""`` when the whole test file reads, names no changed path, walks no tree and
    loads nothing dynamically.

    Fail closed: an unreadable, empty or over-``REFERENCING_SCAN_MAX_BYTES`` file
    (read only in part) re-runs; matching is casefolded, so it can only over-match.
    """
    text = _read_test(tree / file)
    if not text or len(text) >= REFERENCING_SCAN_MAX_BYTES:
        return RERUN_REASON_TEXT_UNKNOWN
    folded = text.casefold()
    if any(needle in folded for needle in needles):
        return RERUN_REASON_TEXT
    if any(marker in folded for marker in _TREE_SCAN_MARKERS):
        return RERUN_REASON_TREE_SCAN
    if any(marker.casefold() in folded for marker in _DYNAMIC_LOAD_MARKERS):
        return RERUN_REASON_DYNAMIC_LOAD
    return ""


# NF-2026-02667 review: a referencing/reach test may import the candidate by a dotted
# string (``mock.patch("pkg.mod.X")``, ``monkeypatch.setattr("pkg.mod.X", ...)``) that
# its static closure never shows; the candidate's own import closure stands in for it.
RERUN_REASON_CANDIDATE_CLOSURE = "candidate_closure_intersects_changed"
RERUN_REASON_CANDIDATE_UNKNOWN = "candidate_closure_unknown"


def _candidate_closure_reason(
    tree: Path, recorded: Mapping[str, Any], changed_keys: set[str]
) -> str:
    """``""`` when no candidate module's import closure touches a changed path.

    Fail closed: a non-canonical candidate path or an unresolvable or over-limit
    closure re-runs the text tiers, as they all did before NF-2026-02667.
    """
    for path in recorded.get(CANDIDATE_DIGESTS_KEY) or {}:
        canonical = _canonical_path(str(path))
        if canonical is None:
            return RERUN_REASON_CANDIDATE_UNKNOWN
        if not str(canonical).endswith(".py") or not (tree / str(canonical)).is_file():
            continue
        try:
            closure = _test_input_closure(tree, str(canonical))
        except _PartialReuseDeclined:
            return RERUN_REASON_CANDIDATE_UNKNOWN
        if {_path_key(row) for row in closure} & changed_keys:
            return RERUN_REASON_CANDIDATE_CLOSURE
    return ""


def _input_reuse_plan(
    selection: NeighbourSelection,
    snapshot: Mapping[str, Any],
    recorded: Mapping[str, Any],
    combined_tree: Mapping[str, Any] | None,
    *,
    workspace: Any,
    candidate_paths: Iterable[Any] | None,
    failed: Sequence[str] = (),
    sides: tuple[str, str] = ("finalization", "accept"),
    corrected_paths: Iterable[Any] | None = None,
) -> dict[str, Any]:
    """The NF-2026-02582 input-digest plan of ``recorded`` (run in ``snapshot``).

    ``failed`` (NF-2026-02607) names the nodes a red record charged: a selected test
    whose inputs did not change re-runs only those of its nodes. The non-import-derived
    tiers re-run only when some path changed: an unchanged tree leaves their inputs
    unchanged as well. NF-2026-02667: then the invariant and contract tiers re-run,
    and a referencing/reach entry re-runs only when its closure or its own text touches
    a changed path (:func:`_text_rerun_reason`); a node id whose file the record ran
    whole is proven by it. ``rerun_reasons`` counts why each test re-ran. ``sides``
    names the recorded and the current tree in every declined reason.
    NF-2026-02717: ``corrected_paths`` (a manager correction since the record) count
    as changed (:func:`_require_same_candidate`), and the plan then also names them,
    each re-run test's reason and the reused record.
    """
    recorded_side, current_side = sides
    proven = _proven_keys(recorded)
    unproven = _unproven_files(recorded)
    tree_root = _tree_root(workspace)
    repo = getattr(workspace, "repo", None)
    if tree_root is None or not isinstance(repo, (str, os.PathLike)) or not str(repo):
        raise _PartialReuseDeclined(f"{current_side}_tree_unknown")
    tree = Path(tree_root)
    corrected = _require_same_candidate(recorded, tree, candidate_paths, corrected_paths)
    finalization_oid = _resolved_commit(
        Path(repo), snapshot.get("snapshot_base_oid"), recorded_side
    )
    accept_oid = _resolved_commit(Path(repo), getattr(workspace, "base_oid", None), current_side)
    deltas = [
        *_delta_paths(snapshot.get("combined_tree"), recorded_side),
        *_delta_paths(combined_tree, current_side),
        *corrected,
    ]
    changed = _changed_since_finalization(Path(repo), finalization_oid, accept_oid, deltas, tree)
    changed_keys = {_path_key(path) for path in changed}
    # Each failed node is charged to the selected entry that names it: itself, or its file.
    selected_keys = {_node_key(test) for test in selection.tests}
    charged: dict[str, list[str]] = {}
    for node in failed:
        node_key = _node_key(node)
        if node_key is None:
            raise _PartialReuseDeclined(f"non_canonical_path:{node}")
        owner = node_key if node_key in selected_keys else _file_key(node_key)
        if owner not in selected_keys:
            raise _PartialReuseDeclined(f"failed_node_outside_selection:{node}")
        charged.setdefault(owner, []).append(node)
    # Every tier entry is parsed (a non-canonical one declines) even on an unchanged tree.
    forced = _tier_files(selection, _ALWAYS_FORCED_TIERS)
    text_tiers = _tier_files(selection, _TEXT_FORCED_TIERS)
    if not changed_keys:
        forced, text_tiers = {}, {}
    needles = _changed_needles(changed)
    closures: dict[str, frozenset[str]] = {}
    texts: dict[str, str] = {}
    candidate_reason: str | None = None  # computed once, on the first text-tier miss
    rerun: list[str] = []
    reused: list[str] = []
    reasons: dict[str, dict[str, Any]] = {}
    # NF-2026-02717: every re-run entry -> its reason (as long as ``rerun`` itself).
    test_reasons: dict[str, str] = {}

    def note(reason: str, entries: Sequence[str]) -> None:
        row = reasons.setdefault(reason, {"count": 0, "paths": []})
        row["count"] += len(entries)
        row["paths"].extend(entries[: max(0, _RERUN_REASON_PATHS - len(row["paths"]))])
        test_reasons.update(dict.fromkeys(entries, reason))

    from .closure_probe_scope import shared_closure_probes

    with shared_closure_probes():
        for test in selection.tests:
            key = _node_key(test)
            if key is None:
                raise _PartialReuseDeclined(f"non_canonical_path:{test}")
            file_key = _file_key(key)
            reason = ""
            if file_key in forced:
                reason = f"{RERUN_REASON_FORCED}:{forced[file_key]}"
            elif key not in proven and file_key not in proven:
                reason = RERUN_REASON_NOT_PROVEN
            elif file_key in unproven:
                reason = RERUN_REASON_UNPROVEN
            elif changed_keys:
                # Canonical: _node_key accepted this very file part.
                file = str(_canonical_path(test.partition("::")[0]))
                if file not in closures:
                    closures[file] = frozenset(
                        _path_key(path) for path in _test_input_closure(tree, file)
                    )
                if closures[file] & changed_keys:
                    reason = RERUN_REASON_CLOSURE
                elif file_key in text_tiers:
                    if file not in texts:
                        texts[file] = _text_rerun_reason(tree, file, needles)
                    reason = texts[file]
                    if not reason:
                        if candidate_reason is None:
                            candidate_reason = _candidate_closure_reason(
                                tree, recorded, changed_keys
                            )
                        reason = candidate_reason
            if reason:
                rerun.append(test)  # the original string: it becomes pytest argv
                note(reason, [test])
                continue
            if key in charged:
                rerun.extend(charged[key])  # only its red nodes: the rest stayed green
                note(RERUN_REASON_CHARGED, charged[key])
                continue
            reused.append(test)
    plan: dict[str, Any] = {
        "rerun": rerun,
        "reused": reused,
        "changed": sorted(changed),
        "finalization_base_oid": finalization_oid,
        "accept_base_oid": accept_oid,
        RERUN_REASONS_KEY: {reason: reasons[reason] for reason in sorted(reasons)},
    }
    if corrected_paths is not None:
        plan.update({
            CORRECTED_PATHS_KEY: list(corrected),
            RERUN_TEST_REASONS_KEY: test_reasons,
            REUSED_RECORD_KEY: {
                "request_id": snapshot.get("request_id"),
                "tree_identity_sha256": snapshot.get("tree_identity_sha256"),
                "snapshot_base_oid": finalization_oid,
                "selected_count": len(recorded["selected"]),
            },
        })
    return plan


def _plan_fields(plan: Mapping[str, Any]) -> dict[str, Any]:
    """The stage-evidence fields of a reuse plan: what was reused, re-run and why.

    NF-2026-02607: also the reused/re-run counts and, for a red resume, the
    previously failed nodes it re-ran (``resumed_failed``). NF-2026-02667: and
    ``rerun_reasons``, a count and the first paths per reason a test re-ran.
    """
    changed = list(plan["changed"])
    fields: dict[str, Any] = {
        "reused_from": plan.get("source", PARTIAL_REUSE_SOURCE),
        "reused_tests": list(plan["reused"]),
        "rerun_tests": list(plan["rerun"]),
        "reused_count": len(plan["reused"]),
        "rerun_count": len(plan["rerun"]),
        RERUN_REASONS_KEY: {
            reason: {"count": int(row["count"]), "paths": list(row["paths"])}
            for reason, row in dict(plan.get(RERUN_REASONS_KEY) or {}).items()
        },
        "finalization_base_oid": plan["finalization_base_oid"],
        "accept_base_oid": plan["accept_base_oid"],
        "changed_paths": changed[:_PARTIAL_REPORTED_PATHS],
        "changed_path_count": len(changed),
    }
    if "resumed_failed" in plan:
        fields["resumed_failed"] = list(plan["resumed_failed"])
    if CORRECTED_PATHS_KEY in plan:
        # NF-2026-02717: a reuse across a manager correction names the corrected
        # paths, why each re-run test re-ran and the green record the rest reused.
        fields[CORRECTED_PATHS_KEY] = list(plan[CORRECTED_PATHS_KEY])
        fields[RERUN_TEST_REASONS_KEY] = dict(plan.get(RERUN_TEST_REASONS_KEY) or {})
        fields[REUSED_RECORD_KEY] = dict(plan.get(REUSED_RECORD_KEY) or {})
    return fields


def _partial_evidence(
    selection: NeighbourSelection, plan: Mapping[str, Any], ran: Mapping[str, Any] | None
) -> dict[str, Any]:
    """The full selection's evidence: the subset run's rows plus which tests were reused.

    ``passed`` is the subset's own verdict (``True`` only when it says so); with no
    subset run every test reused a green record.
    """
    evidence: dict[str, Any] = {**dict(ran or {}), **selection.evidence()}
    if ran is None:
        evidence["duration_seconds"] = 0.0
    elif "passed_neighbours" in ran:
        held = set(ran["passed_neighbours"]) | set(plan["reused"])
        evidence["passed_neighbours"] = [test for test in selection.tests if test in held]
    evidence.update(passed=ran is None or ran.get("passed") is True, **_plan_fields(plan))
    return evidence
