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

NF-2026-02971: the direct tier's ``DIRECT_IMPORTER_CAP`` is per changed module. When a
hub module (more importers than the cap) overflows it, only the files that bind nothing
but hubs are cut, and the importers of every other changed module are kept
(``neighbour_select._direct_importers``, ``accept_neighbour_direct.non_hub_importers``).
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
from contextlib import contextmanager
from dataclasses import replace
from itertools import islice
from pathlib import Path
from typing import Any

from . import accept_neighbour_direct as _direct
from . import accept_neighbour_nodes as _nodes
from . import card_contract_advice as _advice
# The runner's module objects stay facade attributes (``neighbours._finalizer``,
# ``neighbours.host_heavy_slots.hold``): the same objects neighbour_runner holds.
from . import finalize_retry_dispatch as _finalizer  # noqa: F401
from . import host_heavy_slots  # noqa: F401
from . import native_test_impact as _native
from . import test_impact_select as _impact
from . import worker_workspace as _workspace
# NF-2026-02756: the evidence (phase 2.1) and runner (phase 2.2) extractions. This
# module stays the facade: every moved name is re-exported here, and the moved code
# resolves neighbour-lane names through this module at call time (see either
# module's docstring), so a monkeypatch on this module still intercepts its calls.
from .neighbour_evidence import MAX_REPORTED_FAILURES as MAX_REPORTED_FAILURES
from .neighbour_evidence import _digest_entries as _digest_entries
from .neighbour_evidence import _environment_cause as _environment_cause
from .neighbour_evidence import _environment_suspects as _environment_suspects
from .neighbour_evidence import _failed_tests as _failed_tests
from .neighbour_evidence import _failure_kind as _failure_kind
from .neighbour_evidence import _fit_detail as _fit_detail
from .neighbour_evidence import _node_reasons as _node_reasons
from .neighbour_evidence import _output_tail as _output_tail
from .neighbour_evidence import _outside_tree as _outside_tree
from .neighbour_evidence import _refusal as _refusal
from .neighbour_evidence import finalization_neighbour_refusal as finalization_neighbour_refusal
from .neighbour_evidence import red_neighbour_view as red_neighbour_view
from .neighbour_runner import _attempt as _attempt
from .neighbour_runner import _base_red as _base_red
from .neighbour_runner import _digest_has_clipped_test as _digest_has_clipped_test
from .neighbour_runner import _env_skipped_only as _env_skipped_only
from .neighbour_runner import _environment_only_failure as _environment_only_failure
from .neighbour_runner import _neighbour_config_args as _neighbour_config_args
from .neighbour_runner import _rerun_nodes as _rerun_nodes
from .neighbour_runner import _rerun_plan as _rerun_plan
from .neighbour_runner import _run_selection as _run_selection
from .neighbour_runner import _stage_budget_spent as _stage_budget_spent
from .neighbour_runner import neighbour_command as neighbour_command
from .neighbour_runner import neighbour_width as neighbour_width
from .neighbour_runner import run_neighbour_tests as run_neighbour_tests
# NF-2026-02787: the selection extraction (phase 1), same rule: re-exported here, and
# the moved code resolves neighbour-lane names through this module at call time.
from .neighbour_select import _BUDGET_TIER_CHANGED as _BUDGET_TIER_CHANGED
from .neighbour_select import _BUDGET_TIER_INVARIANT as _BUDGET_TIER_INVARIANT
from .neighbour_select import _BUDGET_TIER_RANKED as _BUDGET_TIER_RANKED
from .neighbour_select import _BUDGET_TIER_REACH as _BUDGET_TIER_REACH
from .neighbour_select import _GLOB_SEGMENT as _GLOB_SEGMENT
from .neighbour_select import _TIER_RULE_KEYS as _TIER_RULE_KEYS
from .neighbour_select import _TIER_RULE_NAME as _TIER_RULE_NAME
from .neighbour_select import _UNMAPPED_FALLBACK_ANSWERED as _UNMAPPED_FALLBACK_ANSWERED
from .neighbour_select import _UNMAPPED_MARK as _UNMAPPED_MARK
from .neighbour_select import CONTRACT_GATE_MODULES as CONTRACT_GATE_MODULES
from .neighbour_select import CONTRACT_GATE_TEST as CONTRACT_GATE_TEST
from .neighbour_select import CONTRACT_TIER_PREFIX as CONTRACT_TIER_PREFIX
from .neighbour_select import CONTRACT_TIER_RULES as CONTRACT_TIER_RULES
from .neighbour_select import DEFAULT_NEIGHBOUR_LIMIT as DEFAULT_NEIGHBOUR_LIMIT
from .neighbour_select import DEV_BUDGET_PREFIX as DEV_BUDGET_PREFIX
from .neighbour_select import DEV_NEIGHBOUR_BUDGET_FILES as DEV_NEIGHBOUR_BUDGET_FILES
from .neighbour_select import INVARIANT_TESTS as INVARIANT_TESTS
from .neighbour_select import LANE_IMPACT_MAP as LANE_IMPACT_MAP
from .neighbour_select import LANE_STRUCTURAL as LANE_STRUCTURAL
from .neighbour_select import MAP_DECIDES_REASON as MAP_DECIDES_REASON
from .neighbour_select import MAX_DECLARED_ROOTS as MAX_DECLARED_ROOTS
from .neighbour_select import MAX_DECLARED_TESTS as MAX_DECLARED_TESTS
from .neighbour_select import MAX_DECLARED_TIER_RULES as MAX_DECLARED_TIER_RULES
from .neighbour_select import MAX_IMPACT_COMMAND_CHARS as MAX_IMPACT_COMMAND_CHARS
from .neighbour_select import MAX_NEIGHBOUR_TESTS as MAX_NEIGHBOUR_TESTS
from .neighbour_select import MAX_REFERENCING_TESTS as MAX_REFERENCING_TESTS
from .neighbour_select import MAX_ROOT_GLOB_CHARS as MAX_ROOT_GLOB_CHARS
from .neighbour_select import PRIMARY_TEST_PREFIX as PRIMARY_TEST_PREFIX
from .neighbour_select import REFERENCING_SCAN_FAILED as REFERENCING_SCAN_FAILED
from .neighbour_select import REFERENCING_SCAN_MAX_BYTES as REFERENCING_SCAN_MAX_BYTES
from .neighbour_select import TIER_TRIGGER_ADDED_TEST as TIER_TRIGGER_ADDED_TEST
from .neighbour_select import TIER_TRIGGER_CHANGED as TIER_TRIGGER_CHANGED
from .neighbour_select import TIER_TRIGGER_NEW_RELATIVE_IMPORT as TIER_TRIGGER_NEW_RELATIVE_IMPORT
from .neighbour_select import TIER_TRIGGER_TREE_INVENTORY as TIER_TRIGGER_TREE_INVENTORY
from .neighbour_select import ContractTierRule as ContractTierRule
from .neighbour_select import NeighbourSelection as NeighbourSelection
from .neighbour_select import TierRuleError as TierRuleError
from .neighbour_select import _apply_dev_budget as _apply_dev_budget
from .neighbour_select import _direct_importers as _direct_importers
from .neighbour_select import _impact_lane as _impact_lane
from .neighbour_select import _segment_matches as _segment_matches
from .neighbour_select import _select as _select
from .neighbour_select import _tier_trigger as _tier_trigger
from .neighbour_select import _under_any_root as _under_any_root
from .neighbour_select import _valid_declared_test as _valid_declared_test
from .neighbour_select import _valid_root_glob as _valid_root_glob
from .neighbour_select import _with_contract_gates as _with_contract_gates
from .neighbour_select import _with_primary_tests as _with_primary_tests
from .neighbour_select import _with_reach as _with_reach
from .neighbour_select import _with_referencing as _with_referencing
from .neighbour_select import declared_tier_rules as declared_tier_rules
from .neighbour_select import glob_matches as glob_matches
from .neighbour_select import select_neighbour_tests as select_neighbour_tests
from .neighbour_select import validate_declared_tier_rules as validate_declared_tier_rules
from .platform_io import is_windows
from .sdlc_attribution import is_test_path
from .task_templates import split_command_argv
from .toolchain_authority import RECEIPT_CARD_KEY
from .validation_skip_audit import (
    SKIP_REASONS_UNREADABLE,
    VALIDATION_ENV_SKIPPED,  # noqa: F401 -- kept a facade attribute after the runner split
    is_environment_reason,
    parse_skip_line,
    skip_location_path,
)
from .worker_workspace import ValidationRunError, WorkspaceError

# NF-2026-02560: the finalization neighbour run's first candidate attempt loads the
# test-impact recorder; its rows refresh the canonical map incrementally at accept.
IMPACT_RECORDER_ARG = "-paiworkhub.test_impact_recorder"
IMPACT_RECORDED_KEY = "impact_recorded"
IMPACT_SHARD_KEY = "impact_shard"
# A module larger than this is not parsed for its relative imports; the rule then
# treats the import set as unknown and selects its tests (fail closed).
TIER_IMPORT_SCAN_MAX_BYTES = 4 * 1024 * 1024
# NF-2026-02777: a test binding a changed src/ module's ``<STEM>_MAX_LINES`` ratchet is
# pinned into the neighbour set with this reason (measured: the seam ratchet of
# worker_workspace.py was deferred at accept). A bare path mention is only ranked.
RATCHET_BINDING_REASON = "ratchet_binding"
# NF-2026-02881: so is a test reading a changed src/ module through its quoted path
# segments (SRC / "aiworkhub" / "dashboard_mcp_app.py"): it parses or greps that source.
SOURCE_PATH_READ_REASON = "source_path_read"
# NF-2026-02976: so is a test reading a changed src/ module's ``<module>.__file__``
# (:func:`aiworkhub.accept_neighbour_direct.module_file_reads`): a size or seam ratchet.
MODULE_FILE_READ_REASON = "module_file_read"
# The read the pin needs beside the quoted segments. A test that only loads the module by
# path (``spec_from_file_location``) executes it: it is ranked and capped (NF-2026-01947).
_SOURCE_READ = re.compile(
    r"\.read_(?:text|bytes)\(|(?<![A-Za-z0-9_.])(?:open|ast\.parse|tokenize\.open)\("
)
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
# MAX_REPORTED_FAILURES is owned by neighbour_evidence (a signature default binds it).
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


# NF-2026-02839: a short basename the bare rule above drops still names its file when a
# test spells the path as segments (ROOT / 'data' / 'x.json'); the contract lane owns the
# pattern, the structural lane (neighbour_select._with_referencing) reuses it from here.
_path_segment_pattern = _impact.path_segment_pattern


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
    NF-2026-02584: the native plan's tests join first, pinned like the contract tier,
    and the selection names the method that decided it.
    """
    selection = _native.with_native_entries(selection, declared_commands)
    try:
        return _apply_dev_budget(selection, changed_paths, declared_commands)
    except Exception as exc:  # an unknown cost never drops a test: the selection runs uncut
        return replace(
            selection,
            budget_files=DEV_NEIGHBOUR_BUDGET_FILES,
            budget_reason=f"{DEV_BUDGET_PREFIX}_failed:{type(exc).__name__}",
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


def _native_paths(changed_paths: Iterable[Any]) -> list[str]:
    """Changed paths no Python lane owns: not ``.py``, documentation or runtime state.

    Unlike :func:`_non_python_paths` a test path stays in: a changed ``test_x.c`` must run.
    """
    paths = {_advice._normalize_path(path) for path in changed_paths}
    return sorted(
        path
        for path in paths
        if path
        and not path.endswith((".py", *_DOC_SUFFIXES))
        and not path.startswith(_NON_SOURCE_PREFIXES)
    )


def _recorder_decided(root: Path, selection: NeighbourSelection, paths: Sequence[str]) -> set[str]:
    """The ``paths`` the recorded map answered for in ``selection``'s impact lane."""
    if selection.lane != LANE_IMPACT_MAP:
        return set()
    payload, _problem = _impact.load_map(_impact.map_directory(root) / _impact.MAP_FILE_NAME)
    digests = payload.get("digests") if payload is not None else None
    if not isinstance(digests, Mapping):
        return set()
    # A selection diffed from the recorded head covers content that moved since as well.
    since = selection.lane_reason.startswith("impact_map_since_recorded_head:")
    return {
        path for path in paths
        if path in digests and (since or not _map_state(root, digests, path))
    }


def _with_native_plan(
    root: Path,
    selection: NeighbourSelection,
    changed_paths: Iterable[Any],
    candidate_root: Path | str | None,
) -> NeighbourSelection:
    """NF-2026-02584: attach the native plan of the changed non-Python paths; never raises.

    :func:`_with_dev_budget` adds the plan's tests once every Python tier has run.
    """
    paths = _native_paths(changed_paths)
    if selection.limit == 0 or not paths:
        return selection
    try:
        recorded = _recorder_decided(root, selection, paths)
    except Exception:  # an unreadable map covers nothing: every path needs a native answer
        recorded = set()
    deleted = [
        path for path in paths
        if candidate_root is not None and not os.path.lexists(Path(candidate_root) / path)
    ]
    return _native.with_plan(selection, _native.plan_native(root, paths, recorded, deleted))


def _with_contract_tier(
    root: Path,
    selection: NeighbourSelection,
    changed_paths: Iterable[Any],
    declared_commands: Sequence[str],
    candidate_root: Path | str | None,
) -> NeighbourSelection:
    """:func:`_contract_tier` over the selection with its native plan attached.

    The plan is attached first and a failing tier is named here, with the reason the
    caller would give it, so that failure never drops the native tests.
    """
    changed = tuple(changed_paths)
    selection = _with_native_plan(root, selection, changed, candidate_root)
    try:
        return _contract_tier(root, selection, changed, declared_commands, candidate_root)
    except Exception as exc:
        failed = f"{CONTRACT_TIER_PREFIX}_failed:{type(exc).__name__}"
        return replace(selection, contract_tier_reason=failed)


def _contract_tier(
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
) -> tuple[tuple[str, str, re.Pattern[str], str, re.Pattern[str] | None], ...]:
    """NF-2026-02777: each changed ``src/`` module path, its ``<STEM>_MAX_LINES`` needle
    and the module-level ratchet binding pattern :func:`_stem_patterns` owns. The path is
    only the pin's reported changed path; it is never matched literally. NF-2026-02881:
    then the module's basename and its quoted-segment read pattern
    (:func:`aiworkhub.test_impact_select.path_segment_pattern`, ``None`` without a parent)."""
    rows: list[tuple[str, str, re.Pattern[str], str, re.Pattern[str] | None]] = []
    for path in production:
        name = path.rsplit("/", 1)[-1]
        segments = _path_segment_pattern(path)
        rows.append((
            path,
            f"{name[: -len('.py')].upper()}_MAX_LINES",
            _stem_patterns([name[: -len(".py")]])[1],
            name,
            re.compile(segments) if segments is not None else None,
        ))
    return tuple(rows)


def _structural_pin(
    text: str, patterns: Sequence[tuple[str, str, re.Pattern[str], str, re.Pattern[str] | None]]
) -> tuple[str, str] | None:
    """NF-2026-02777: ``(reason, changed path)`` when ``text`` pins its test, else ``None``.

    A test binding a changed module's ``<STEM>_MAX_LINES`` ratchet pins, as
    ``ratchet_binding``: it checks the file itself (line count, seam names), so no rank
    cap, budget or reuse may move it out of the accept run. NF-2026-02881: so does a test
    reading the changed module's source text or AST through its quoted path segments
    (``SRC / "aiworkhub" / "dashboard_mcp_app.py"`` with a ``read_text``/``read_bytes``/
    ``open``/``ast.parse`` call, :data:`_SOURCE_READ`), as ``source_path_read``: 0.13.42
    accepted a change its sqlite-URI guard read that way, ranked past the referencing cap.
    A test that merely names the module's repo path or file name, or loads it by path
    without reading its text, is ranked and capped by :func:`_referencing_rank`, never
    pinned. A ratchet binding is reported first.

    NF-2026-02976: last, a test reading a changed module's ``<module>.__file__`` through a
    name an import binds to it (:func:`aiworkhub.accept_neighbour_direct.module_file_reads`)
    pins as ``module_file_read``; its own ``__file__`` never does.
    """
    for path, needle, ratchet, _name, _segments in patterns:
        if needle in text and ratchet.search(text):
            return RATCHET_BINDING_REASON, path
    for path, _needle, _ratchet, name, segments in patterns:
        if (
            segments is not None
            and name in text
            and segments.search(text)
            and _SOURCE_READ.search(text)
        ):
            return SOURCE_PATH_READ_REASON, path
    modules = {
        found[0]: path
        for path, *_rest in patterns
        if (found := _direct.module_name(path)) is not None and not found[1]
    }
    read = _direct.module_file_reads(text, tuple(modules)) if modules else frozenset()
    for module, path in modules.items():
        if module in read:
            return MODULE_FILE_READ_REASON, path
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


def _primary_test_path(path: str) -> str:
    """``tests/test_<stem>.py``: the primary test file of production module ``path``.

    No stem-to-test helper existed in this module when the tier was added.
    """
    stem = posixpath.splitext(posixpath.basename(path))[0]
    return f"{_TESTS_DIR}/test_{stem}.py"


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


def neighbour_authority(card: Mapping[str, Any], command: str) -> dict[str, Any]:
    """The card with ``command`` as its only validation and no card-bound keys.

    NF-2026-02584: native entries among the command's tests become their own commands; a
    refused one (a malformed declaration) raises, so the stage refuses and names it.
    """
    authority = {key: value for key, value in card.items() if key not in _CARD_ONLY_KEYS}
    try:
        authority["validation"] = _native.expand_command(command)
    except _native.NativeRefusal as exc:
        raise WorkspaceError(str(exc)) from exc
    return authority


# NF-2026-02914: a post-accept sweep of thousands of node ids built a pytest argv the
# runner echoed whole into its refusal reason. The argfile form passes the same tests as
# ``@<path>`` (pytest reads one argument per line); the path is one argv-safe token,
# relative to the run's cwd (the tree), like the config pin.
_ARGFILE_PATH = re.compile(r"[A-Za-z0-9_.][A-Za-z0-9_./-]*")


def argfile_command(command: str, tests: Sequence[str], argfile: str) -> str | None:
    """``command`` with its test list passed through ``@argfile``; ``None`` when it cannot be.

    ``command`` must be :func:`neighbour_command`'s own output for ``tests`` (any width,
    recorder or not): it ends with the space-joined ``tests`` and `` -q``, and exactly that
    tail becomes ``@<argfile> -q`` -- every option before it is kept byte for byte. A
    command of any other shape, an empty selection or an ``argfile`` that is not one
    relative argv-safe token yields ``None`` (the caller runs the command unchanged).
    """
    if not tests or not isinstance(command, str) or not _ARGFILE_PATH.fullmatch(argfile):
        return None
    if ".." in argfile.split("/"):
        return None
    suffix = " " + " ".join(tests) + " -q"
    if not command.endswith(suffix):
        return None
    return f"{command[: -len(suffix)]} @{argfile} -q"


def _strip_ansi(text: str) -> str:
    return _ANSI_ESCAPE.sub("", text)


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
        # NF-2026-02584: a native command's row says nothing about a skipped pytest file.
        rows = _native.pytest_rows(rows, selection.tests)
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


# Lexically absolute: POSIX ``/x``, Windows ``C:\x`` / ``C:/x``, or a UNC ``\\x``.
_ABSOLUTE_PATH = re.compile(r"(?:[A-Za-z]:)?[\\/]")


def _tree_root(workspace: Any) -> str | None:
    """The tree a neighbour run executes in, or ``None`` when ``workspace`` names none."""
    path = getattr(workspace, "path", None)
    return os.fspath(path) if isinstance(path, (str, os.PathLike)) and str(path) else None


# NF-2026-02574: the cause keys ``_view_detail`` emits before everything else, so the
# 500-char head of the stored error text always carries them.
_DETAIL_HEAD_KEYS = ("failure_kind", "cause", "exit_code")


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
        # create_workspace seeds a sparse closure (its validation rows' tests and
        # their imports included); a neighbour test gets the full tree, or under
        # ``validation_checkout: "sparse"`` that closure plus materialize globs and a
        # full-tree rerun on a missing input (NF-2026-02952). forbidden never prunes.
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
    # NF-2026-02951: with ``candidate_root`` the selector's last step drops every test
    # whose file is missing from the snapshot tree this run executes in (canonical can
    # move after the snapshot is sealed); they are named under ``absent_in_tree``.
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

    # NF-2026-02952: what a sparse validation tree did (closure added, expanded to full);
    # the canonical-HEAD base tree's own notes sit under ``base_validation_tree``.
    tree_notes: dict[str, Any] = {}
    base_notes: dict[str, Any] = {}

    def candidate_attempt(authority: Mapping[str, Any], meta: Mapping[str, Any]) -> list[dict[str, Any]]:
        try:
            rows = _with_sparse_fallback(
                workspace, repo_root, lambda: run(workspace, authority, meta), tree_notes
            )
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
            # A sparse base tree gets the selection first, and one missing an input
            # reruns on full: a missing input must never excuse a red node.
            try:
                _add_selection_closure(ws, repo_root, selection.tests, base_notes)
                return _with_sparse_fallback(
                    ws, repo_root, lambda: run(ws, authority, meta), base_notes
                )
            finally:
                if base_notes:
                    tree_notes["base_validation_tree"] = base_notes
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
        # NF-2026-02952: tests chosen after provisioning join a sparse tree first.
        _add_selection_closure(workspace, repo_root, selection.tests, tree_notes)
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
        failed.update(tree_notes)  # NF-2026-02952: empty unless a sparse tree acted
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
    evidence.update(tree_notes)  # NF-2026-02952: empty unless a sparse tree acted
    return evidence


def _sparse_tree_git() -> dict[str, Any]:
    """The Git runner, timeout and refusal of a neighbour tree's sparse steps."""
    return {
        "run": _workspace._run,
        "timeout": _workspace.WORKTREE_CREATE_TIMEOUT_SECONDS,
        "failure": lambda detail: WorkspaceError(
            "neighbour_tree_full_expansion_failed:" + detail[-300:]
        ),
    }


def _with_sparse_fallback(
    ws: Any, repo_root: Path | str, attempt: Callable[[], Any], notes: dict[str, Any]
) -> Any:
    """``attempt`` on ``ws``; a sparse validation tree reruns once on full (NF-2026-02952)."""
    from . import worker_materialize

    tree = _tree_root(ws)
    return worker_materialize.rerun_full_on_missing_input(
        Path(tree) if tree else None, Path(repo_root), attempt, record=notes,
        **_sparse_tree_git(),
    )


def _add_selection_closure(
    ws: Any, repo_root: Path | str, tests: Sequence[str], notes: dict[str, Any]
) -> None:
    """Add the selected tests (file + import closure) to a sparse ``ws`` (NF-2026-02952)."""
    from . import worker_materialize

    tree = _tree_root(ws)
    if tree:
        worker_materialize.add_validation_closure(
            Path(tree), Path(repo_root), tests, record=notes, **_sparse_tree_git()
        )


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
    """The first of ``nodes`` that is no selected test nor a node of one, else ``""``.

    NF-2026-02584: with a native entry selected every node counts as outside. The runner
    runs every row, so a native command may be red beside the pytest nodes, and a rerun or
    resume of the nodes alone would turn green without it.
    """
    selected = set(tests)
    mixed = any(_native.is_native_entry(test) for test in selected)
    # NF-2026-02729: a bare file id (a collection error) is inside the selection when any
    # selected entry is a node id of that file, not only when the file itself is listed.
    selected_files = {test.split("::", 1)[0] for test in selected}
    for node in nodes:
        if mixed or not (
            _NODE_ID.fullmatch(node)
            and (
                node in selected
                or node.split("::", 1)[0] in selected
                or ("::" not in node and node in selected_files)
            )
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
