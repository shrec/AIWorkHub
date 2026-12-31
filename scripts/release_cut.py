#!/usr/bin/env python3
"""Cut one AIWorkHub release as a single deterministic, ordered run.

    python scripts/release_cut.py VERSION [--dry-run] [--push] [--skip-wsl] [--full-suite]
        [--skip-first-contact] [--wsl-baseline PATH] [--wsl-python PATH]
        [--allow-dirty PATH ...]

Write the release documents first: CHANGELOG.md, vscode-extension/CHANGELOG.md
and both READMEs name VERSION, and that prose is the one manual part. This
script does the rest of the release procedure in order, stops at the first
failing step with a one-line reason, and ends with one JSON summary line on
stdout. A failure after the bump prints one recovery line before it, naming
what the cut already changed and what a rerun of the same command needs:
before the release commit, a restore of what the bump rewrote; from the
release commit on, nothing, as the rerun keeps that commit (NF-2026-03197).
Each line is flushed as it is printed: with stdout redirected to a file, the
file names the step that runs.

Preflight, read-only (``--dry-run`` prints the plan and runs only these):

  version         VERSION is above the canonical version and follows the
                  rollover x.y.99 -> x.(y+1).0, never x.y.100; or equals it
                  while tag vVERSION is absent (a local VSIX build already
                  wrote the working version, NF-2026-02783: the bump is then
                  a no-op; or a cut whose CI was red left its release commit
                  untagged, NF-2026-03197, and HEAD, that commit or a fix on
                  top of it, becomes the release commit)
  changelog       CHANGELOG.md has a non-empty [VERSION] section and the
                  extension CHANGELOG a "## VERSION —" one
  readme          README.md and vscode-extension/README.md each carry exactly
                  one "## What's new in" section, and it names VERSION
  worktree        only the release documents, the release ledger and
                  --allow-dirty paths are dirty; generated files are clean;
                  an --allow-dirty prefix over what the VSIX is built from
                  (vscode-extension/, src/aiworkhub/) is refused before any
                  step runs
  branch          HEAD is main
  tag_free        tag vVERSION exists neither here nor on origin (git ls-remote;
                  an origin that cannot be read fails the step); a built line of
                  VERSION in .aiworkhub/releases.jsonl for another commit is named
                  as an unpublished build, which the receipt step supersedes, and
                  an installed line of VERSION fails the step (NF-2026-03197)
  gh              only with --push: gh auth status; gh missing or not logged in
                  fails the step, as the tag waits for the CI gh reads
  wsl             a Windows host whose WSL interpreter (python3, or the absolute
                  POSIX path --wsl-python names) imports pytest, xdist and
                  pytest_timeout, whose wslpath -a names .scratch/release/VERSION
                  under /mnt/, and a readable --wsl-baseline
  first_contact   each scripts/first_contact_baselines/*.json parses as a replayable
                  baseline and its clone exists in
                  .aiworkhub/runtime/first_contact/sources/CORPUS_ID; a baseline that
                  does not parse or a missing clone (named with the corpus id, its clone
                  URL and the directory) fails the step before the bump changes
                  anything. It replays nothing: the cut step first_contact_replay does,
                  after both suites (NF-2026-03138). No baseline files skips both steps;
                  --skip-first-contact skips both, and the JSON summary's
                  skip_first_contact says so
  store_snapshot  aiworkhub.shared_store_guard copies .aiworkhub's four tracked
                  stores (needfix, roadmap, memory, kb) and a sentinel of their
                  row counts to .aiworkhub/runtime/store_snapshots/; a store that
                  already lost rows since the last snapshot fails the step.
                  --dry-run copies nothing and only checks
  private_names   aiworkhub.private_names scans every TEXT column of the git-tracked
                  .aiworkhub/**/*.sqlite against the local deny list
                  .aiworkhub/local/private_names.json; a hit fails the step naming
                  store, table, column and row count, never the name. It also scans
                  what the previous release tag..HEAD adds (added lines of tracked
                  text files, added paths, commit messages), naming path or commit
                  sha and line; no previous release tag fails the step; no list
                  skips the step

The cut:

  bump            release_metadata.bump: the canonical version and projections;
                  when HEAD already carries VERSION in every release file the
                  step says so and bumps nothing
  metadata_check  release_metadata.check --tag vVERSION
  host_tests      the suite on this host, xdist workers derived from
                  os.cpu_count() with headroom; every run here and in
                  wsl_tests passes --timeout=PYTEST_TIMEOUT_SECONDS
                  (pytest-timeout), so a stuck test fails with its stack
                  instead of hanging the cut, and PYTEST_HANG_OPTIONS
                  (faulthandler_timeout FAULTHANDLER_HEADROOM_SECONDS past
                  that limit, faulthandler_exit_on_timeout=true), so a test
                  pytest-timeout's thread method never ends dumps every
                  thread and ends its worker, and XDIST_NO_RESTART_OPTION
                  (--max-worker-restart=0), so a crashed worker, one that
                  faulthandler ended included, ends the run instead of xdist
                  replacing it (NF-2026-01147); a run with no new output and,
                  on this host, no new test directory directly under a
                  popen-gw*/ worker directory (under the basetemp itself on
                  a serial run) for STALL_BUDGET_SECONDS has its process
                  tree ended and fails the step, naming the basetemp entries
                  touched last; a write inside a test directory that already
                  exists, a leaked writer's included, is no progress; a run
                  that exits 0 or 1 reaches a verdict only when its record
                  holds each node the run collected as finished: none never
                  started and none a crashed worker's, else the step fails
                  naming how many; up to
                  LOAD_RERUN_MAX_NODES failed node ids get one serial rerun,
                  and only a node that
                  fails again stops the cut. It runs the test-impact selection
                  (aiworkhub.test_impact_select) from the last v* tag on HEAD's
                  first parent to the working tree, its diff less each file
                  only the bump rewrote and each release document only its
                  release text changed, whose text RELEASE_TEXT_TESTS assert
                  instead, plus the invariant tests and every changed test
                  file, when the recorded map records every changed path as it
                  is now or was at that tag, the release documents and the
                  bump's rewrites excepted; a path
                  the map does not record adds the test modules under tests/
                  that name it, by a path literal, an import or a fixture
                  module that loads it (referencing_tests, _impact_targets);
                  otherwise, or with --full-suite, a full_suite_required
                  token in the CHANGELOG [VERSION] notes, no previous tag, an
                  unrecorded path no test names or a scan that cannot
                  decide, or a selector that raises or answers
                  full_suite_required, the whole tests directory; only that
                  whole-suite run loads -p aiworkhub.test_impact_recorder,
                  which records the map the next cut narrows with, and the
                  narrowed run and every serial rerun never do. wsl_tests
                  runs the same targets without the plugin. A cut that fails
                  after the bump records what each suite run proved in
                  .scratch/release/VERSION/resume.json, but for a host run
                  with an --allow-dirty path dirty that HEAD holds (an
                  untracked one keys the host entry by its bytes'
                  sha256, NF-2026-03138); the rerun of VERSION
                  resumes a suite whose entry matches its inputs (version,
                  base tag, interpreter, per-test limit and, for WSL, the
                  baseline): it runs the node ids that failed there plus the
                  impact selection since the entry's commit, and any other
                  suite, or a run asked for everything, runs the selection
                  above, as does one whose recorded node is gone (its file
                  missing, or pytest exiting 4), its entry dropped. The JSON
                  summary's test_selection names the lane (resume when the
                  host suite resumed), the base tag, the count and the
                  reason. CI on push still runs the full suite.
  package         npm --prefix vscode-extension run package
  commit          git commit "release: VERSION" of exactly the release files;
                  when HEAD already carries VERSION in every release file, HEAD
                  is the release commit and nothing is committed (NF-2026-03197)
  wsl_tests       a git archive of HEAD written under .scratch/release/VERSION,
                  which WSL names by its wslpath -a path and which must lie
                  under /mnt/, extracted by WSL into
                  /tmp/aiworkhub-release-VERSION-tree on the Linux filesystem
                  and run there with MSYS_NO_PATHCONV=1, only after the host
                  suite has finished; every WSL command takes absolute paths
                  behind a cd guard; a failing node id absent from
                  --wsl-baseline stops the cut, unless it
                  passes the same one serial rerun as host_tests, and a run
                  whose record leaves a node unfinished stops it as there
                  (NF-2026-01147); before the
                  suite, git init, add -A and commit (identity given with -c)
                  make the extracted tree a one-commit repository, which the
                  tests that run git against the checkout need, and a failing
                  git command stops the cut with its stderr. Every run of the
                  suite finds failing shims of the provider CLIs first on PATH
                  (NF-2026-02900), written to
                  /tmp/aiworkhub-release-VERSION-shims, so no test starts a
                  real one
  first_contact_replay
                  scripts/first_contact_canary.py --replay of each
                  scripts/first_contact_baselines/*.json, sorted, one after another
                  (each run's index already uses every core but the headroom), against
                  the clone in .aiworkhub/runtime/first_contact/sources/CORPUS_ID, its
                  artifact in .scratch/release/VERSION/first_contact_CORPUS_ID.json,
                  once, after both suites passed (NF-2026-03138), so a cut whose suite
                  fails runs none. Token-free: --with-card is never passed. A replay
                  that exits non-zero (named by its regressions or its failed steps)
                  fails the step after the release commit, which the rerun keeps as its
                  release commit, and the resume record holds both suites' verdicts, so
                  the rerun runs only their failed and impacted tests. No baseline files
                  and --skip-first-contact skip it as they skip first_contact
  receipt         scripts/release_receipt.py record; its built line names the
                  unpublished build of VERSION it supersedes, if any
  store_check     the four tracked stores are not behind this cut's snapshot;
                  one that lost rows, or whose highest id dropped, is restored
                  from the snapshot (sqlite backup API, never git) and the cut
                  fails naming the store and its before and after counts
  push            only with --push: git push origin refs/heads/main, main alone,
                  never --force

The watch, the tag and its push (NF-2026-03197: only a commit whose CI is green is
tagged, so a red CI leaves VERSION free):

  ci-watch        only with --push: aiworkhub.recipes.ci_failures.collect for the
                  pushed release commit every CI_WATCH_POLL_SECONDS for up to
                  --ci-watch-minutes, reads only; red names workflow, job and step
                  and fails with no tag made (fix main with ordinary commits and
                  rerun the same command; when every red job was cancelled or timed out,
                  the cut names the gh run rerun to use instead); unsettled or unreadable
                  fails as well
  tag             git tag vVERSION on the release commit, as before; a tag that
                  already names that commit is kept, one on another commit fails
                  the step, and no step moves a tag
  push-tag        only with --push: git push origin refs/tags/vVERSION, the tag
                  alone, never --force
  release-watch   only with --push: gh release view vVERSION until the GitHub
                  Release exists and is not a draft, at ci-watch's pace and bound

Without --push the cut ends with the local tag and the push step prints the publish
order: git push origin refs/heads/main, wait until the CI of the release commit is green,
then git push origin refs/tags/vVERSION. --push with --ci-watch-minutes 0 would tag a
commit whose CI nobody saw, so it is refused before any step runs.

Continuation (NF-2026-03197): from the receipt on, .scratch/release/VERSION/
continuation.json holds the release commit, the VSIX's sha256 and the tail steps that
finished. A rerun of the same command continues at the first unfinished one while HEAD is
that commit, the VSIX has that digest and tag vVERSION, if it exists, names that commit;
anything else runs the ordinary steps.

Progress records (NF-2026-01131): every suite run, on the host and in WSL,
loads -p aiworkhub.release_node_progress, which appends each node's start and
outcome to a record in .scratch/release/VERSION/ as the run goes (WSL writes it
through its wslpath -a name), behind a header the cut writes first: the run's
inputs and their digest, the commit its tree is described by and the nodes it
carries. A whole-suite run writes STEP_progress.jsonl; a narrowed or resumed run
writes STEP_inflight.jsonl and a serial rerun STEP_rerun_inflight.jsonl, which no
carry reads. Only a rerun of VERSION whose suite has no resume.json entry and
whose normal selection is the whole suite skips what a matching progress record
holds as passed, but for what the impact selection since that commit selects
again; a record that cannot be read whole, names no commit or does not match
skips nothing, and neither does the run again after a carried run that collected
nothing. A stalled run names the nodes its record holds as running. A run that
exits 0 or 1 while its record holds a node as started and not finished, or as one
a crashed worker was running (NF-2026-01147), fails its step without a verdict, so
no resume.json entry vouches for what it never ran: the rerun of VERSION runs it.

Every subprocess goes through one injectable runner (``Host.runner``), so the
tests never run npm, WSL or git push. The version, changelog and README rules
belong to scripts/release_metadata.py and the receipt to
scripts/release_receipt.py; this script orders them and adds no second copy.
On this host it writes nothing outside the repository: the archive, the host
suite's basetemps (b, and br for its serial rerun) and the step logs live under
.scratch/release/VERSION. When a cut starts (bump), it first renames its own b and br, if
an earlier attempt left them, to bx-1, bx-2 in the same directory, so pytest finds no old
basetemp to delete serially (17 minutes of silence measured, inside the stall window); a
rename that fails is reported and leaves the directory, never aborting the cut. Then a
daemon thread deletes those renamed directories, any version's renamed leftover of an
interrupted prune, and every other version's b and br while the host suite runs, never a
log, baseline or archive beside them. A resumed run does the same, also one that carries
its host suite and runs none again: the resume and carry records sit beside b, not in it,
and the stall watch reads only the basetemp of the run in progress, so no decision reads an
earlier attempt's. The report waits for it at most
BASETEMP_PRUNE_JOIN_SECONDS: the JSON summary's pruned_basetemps names what it
removed and what it could not, which never fails the cut. Inside
WSL, the extracted tree is /tmp/aiworkhub-release-VERSION-tree and pytest's
basetemp its sibling /tmp/aiworkhub-release-VERSION, both on the Linux
filesystem, which the POSIX suite needs for sockets and file modes and where
it does not sit in IO wait as on the 9p-mounted /mnt/; the cut removes both
before and after the run, pass or fail. Two steps stay outside the cut:
installing the VSIX (``code --install-extension``) writes to the editor's own
extension directory, and ``release_receipt.py confirm`` needs the version the
installed extension's server reports after a reload.
"""

from __future__ import annotations

import argparse
import contextlib
import ctypes
import hashlib
import importlib.util
import io
import itertools
import json
import math
import os
import re
import shlex
import shutil
import signal
import stat
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path, PurePosixPath, PureWindowsPath
from types import ModuleType
from typing import IO, Any, Callable, Mapping, Protocol, Sequence


def _load_sibling(name: str, directory: Path | None = None) -> ModuleType:
    """Load a module by path, as scripts/ is not a package: from ``directory``, else scripts/."""

    folder = Path(__file__).resolve().parent if directory is None else directory
    path = folder / f"{name}.py"
    spec = importlib.util.spec_from_file_location(f"aiworkhub_{name}", path)
    if spec is None or spec.loader is None:
        raise ImportError(f"cannot load {path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


release_metadata = _load_sibling("release_metadata")


def _src_module(name: str) -> ModuleType:
    """The aiworkhub module ``name``, in-process: imported from this repository's src/ when
    the interpreter has no aiworkhub of its own."""

    try:
        import aiworkhub  # noqa: F401
    except ModuleNotFoundError:
        sys.path.insert(0, str(REPO_ROOT / "src"))
    return importlib.import_module(name)


def _impact_modules() -> tuple[ModuleType, ModuleType]:
    """``aiworkhub.accept_neighbour_tests`` and ``aiworkhub.test_impact_select``, in-process.

    Imported only when a cut decides its test lane (_src_module); an import failure is
    the caller's full-suite fallback.
    """

    neighbours = _src_module("aiworkhub.accept_neighbour_tests")
    impact = _src_module("aiworkhub.test_impact_select")
    return neighbours, impact


def stamp_impact_head(root: Path, commit: str) -> tuple[str | None, str]:
    """NF-2026-02742: ``recorded_head`` for the map once the release commit exists.

    The whole-suite run records after the bump rewrote the release files, so its merge
    found them differing from the commit then checked out and wrote no ``recorded_head``:
    the accept lane's since-recorded-head selection stayed off until a manual rebuild.
    Re-verified against the release commit (``test_impact_recorder.stamp_recorded_head``)
    the recorded tree is that commit. Returns ``(commit or None, reason)``; a map that
    does not match (a narrowed cut keeps the old one) is ``not_verified``, and an import
    or I/O failure is named, never raised: the commit step's verdict stands.
    """

    try:
        recorder = _src_module(TEST_IMPACT_RECORDER_PLUGIN)
        head = recorder.stamp_recorded_head(Path(root), commit)
    except Exception as exc:  # noqa: BLE001 -- named in the step summary, never a raise
        return None, f"recorded_head_failed:{type(exc).__name__}"
    return head, "stamped" if head else "not_verified"


def _node_progress() -> ModuleType:
    """NODE_PROGRESS_PLUGIN in-process (_src_module), the one reader and writer of a record."""

    return _src_module(NODE_PROGRESS_PLUGIN)


REPO_ROOT = Path(__file__).resolve().parents[1]
# The tracked list of known WSL failures; a release input lives in the repository,
# never in .scratch, which may be cleared at any time.
WSL_BASELINE = REPO_ROOT / "scripts" / "wsl_known_failures.txt"
SCHEMA_ID = "aiworkhub.release_cut.v1"
MAIN_BRANCH = "main"
REMOTE = "origin"
EXTENSION_DIR = "vscode-extension"
# What `npm run package` builds the VSIX from: the extension's own files and the
# Python runtime it bundles (vscode-extension/test/package-vsix.js, PY_RUNTIME_SRC;
# tests/test_release_cut.py asserts the identity).
PACKAGED_ROOTS: tuple[str, ...] = (EXTENSION_DIR, "src/aiworkhub")
RECEIPT_SCRIPT = "scripts/release_receipt.py"
# The tracked ledger scripts/release_receipt.py appends to. Its owner is
# aiworkhub.sdlc_deploy_proof.LEDGER_REL (tests/test_release_cut.py asserts the
# identity). A cut leaves its own "built" line uncommitted: the next cut's
# release commit carries it.
RELEASE_LEDGER = ".aiworkhub/releases.jsonl"
# The WSL interpreter unless --wsl-python names another: python3 or an absolute POSIX path.
WSL_PYTHON = "python3"
# What the wsl preflight makes that interpreter import before the cut changes anything:
# its suite runs with -n (xdist) and --timeout (pytest_timeout).
WSL_SUITE_MODULES: tuple[str, ...] = ("pytest", "xdist", "pytest_timeout")
WSL_IMPORT_PROBE = f"import {', '.join(WSL_SUITE_MODULES)}"
# wslpath -a must place the scratch directory on a mounted Windows drive.
WSL_MOUNT_ROOT = "/mnt/"
# What a guarded WSL command exits with when WSL cannot enter its directory.
WSL_CD_FAILED = 97
# pytest's basetemp inside WSL, on the Linux filesystem, and with a -tree suffix the
# HEAD tree the suite runs in (ReleaseCut.wsl_tree); both removed before and after the run.
WSL_BASETEMP_PREFIX = "/tmp/aiworkhub-release-"
# Run in order in the extracted WSL tree before its suite: ``git archive`` carries no
# .git, and the suite's tests that run git against the checkout need a repository. The
# identity rides on -c, so WSL needs no git config of its own.
WSL_TREE_GIT_IDENTITY = ("-c", "user.name=release", "-c", "user.email=release@localhost")
WSL_TREE_GIT_COMMANDS: tuple[tuple[str, ...], ...] = (
    ("git", "init", "-q"),
    ("git", *WSL_TREE_GIT_IDENTITY, "add", "-A"),
    ("git", *WSL_TREE_GIT_IDENTITY, "commit", "-q", "-m", "release-tree"),
)
# NF-2026-02900: in WSL a provider CLI name can resolve to the Windows CLI through interop,
# so a test that reached a probe (``opencode models``) started a real session. Every WSL
# suite run puts failing shims first on PATH (_wsl_shimmed): the names the adapters resolve
# (_wsl_shim_names) and these two, which no adapter resolves today. Only the cut does this.
WSL_EXTRA_SHIM_NAMES: tuple[str, ...] = ("glm", "kimi")
# What a suite run exits with when a shim cannot be written, so pytest never starts.
WSL_SHIM_FAILED = 96
WSL_SHIM_LINES: tuple[str, ...] = (
    "#!/bin/sh",
    'echo "release cut: a WSL test tried to start the real CLI ${0##*/} $*" >&2',
    "exit 1",
)
# parallelism_fallback in .aiworkhub/config/development_rules.json: at least a
# quarter of the cores stays free for the MCP server and editor on this host.
HOST_TEST_HEADROOM_FRACTION = 0.25
GIT_TIMEOUT_SECONDS = 120.0
LONG_GIT_TIMEOUT_SECONDS = 900.0
# pytest-timeout's per-test limit, which every host and WSL suite run passes, the
# serial reruns included. The 0.13.3 cut sat ~55 min in host_tests on a test that
# never ended; with the limit such a test fails instead of hanging the cut. Under
# xdist on Windows pytest-timeout ends the worker, so the log names the node as
# crashed and the thread dump stays in that worker's stderr, not in the cut log.
# The same suite run with --timeout=420
# finished in 26.5 min; 600 s keeps headroom for a slow test under full xdist load.
PYTEST_TIMEOUT_SECONDS = 600
# NF-2026-01097: three cuts (0.13.24 #3, 0.13.25 #2) sat at 99% for 20+ min, and
# pytest-timeout's thread method never fired; the cut run with PYTEST_ADDOPTS setting
# both of these options did not hang. So every host and WSL suite run, the serial reruns
# included, passes PYTEST_HANG_OPTIONS after --timeout: once one test has run
# FAULTHANDLER_TIMEOUT_SECONDS, faulthandler dumps every thread to stderr and ends its
# process (an xdist worker, which xdist reports crashed with that node). The headroom
# past the per-test limit leaves pytest-timeout, which fails the test by name, the first
# word; the stall guard below waits longer than both.
FAULTHANDLER_HEADROOM_SECONDS = 60
FAULTHANDLER_TIMEOUT_SECONDS = PYTEST_TIMEOUT_SECONDS + FAULTHANDLER_HEADROOM_SECONDS
PYTEST_HANG_OPTIONS: tuple[str, ...] = (
    "-o",
    f"faulthandler_timeout={FAULTHANDLER_TIMEOUT_SECONDS}",
    "-o",
    "faulthandler_exit_on_timeout=true",
)
# NF-2026-01147: faulthandler ending a worker is by design, but xdist then started another:
# in release 0.13.26 run 2 a heap census test sat 11 min in gc.collect(), faulthandler ended
# its worker, and the replacement produced nothing for 20 min, until the stall guard ended
# the run. So every host and WSL suite run passes this right after -n, the serial reruns
# included, where -n 0 starts no worker: a crashed worker ends the run. xdist reports the
# node that worker was running failed, in phase XDIST_CRASH_PHASE, or none when it crashed
# between two nodes, lets every other worker finish what it holds, hands out nothing more
# and exits 1, or 0 when no node failed, as after a run whose tests merely failed or passed.
# So a run never goes green on its exit or the serial rerun of its failed nodes alone: its
# record must hold every node the run collected as finished (ReleaseCut._require_finished).
XDIST_NO_RESTART_OPTION = "--max-worker-restart=0"
# The phase of the failed report xdist makes up for the node a crashed worker was running
# (DSession.handle_crashitem), which aiworkhub.release_node_progress records as that node's
# finish line: the node itself never finished.
XDIST_CRASH_PHASE = "???"
# What pytest exits with after a run that ended by itself: 0 when every node it ran passed,
# 1 when some failed; a run a crashed worker ended exits either. Only after one of these
# may a suite step reach a verdict (ReleaseCut._require_finished).
PYTEST_VERDICT_EXITS: tuple[int, ...] = (0, 1)
# NF-2026-02312: on 2026-11-17 host_tests stopped advancing at 06:29 (no new basetemp
# entry across 12 xdist workers) and the cut waited until it was cancelled at 08:08;
# --timeout=600 did not end it. A suite run without progress, no new output and no new
# test directory, for this long is ended with its process tree (_run_watched). Twice
# the per-test limit: a legitimately slow test holds its worker at most
# PYTEST_TIMEOUT_SECONDS, and its result is printed when it ends. NF-2026-01097: any
# mtime change under the basetemp used to count as progress, so a Source Graph writer a
# finished e2e test leaked, still rewriting popen-gw11/<test>/repo_b/.aiworkhub/
# source_graph/source_graph.sqlite 20 min after that test ended, held the 0.13.24 and
# 0.13.25 cuts open; only a test directory that is new is progress now (_basetemp_scan).
STALL_BUDGET_SECONDS = 2.0 * PYTEST_TIMEOUT_SECONDS
# Seconds between two looks of the watchdog, so watching costs no CPU worth measuring.
STALL_POLL_SECONDS = 10.0
# The most entries one look lists under a basetemp, which bounds a look on any suite.
STALL_SCAN_MAX_ENTRIES = 20_000
# How pytest-xdist names each worker's own basetemp directory (popen-gw0, popen-gw1, ...):
# under xdist a test's directory sits in its worker's, in a serial run in the basetemp.
XDIST_WORKER_DIR_PREFIX = "popen-gw"
# How long a finished or ended suite run's output pipes may take to close.
PIPE_DRAIN_SECONDS = 10.0
PIPE_READ_BYTES = 65_536
# The pytest option every suite run passes, by which run_subprocess tells one apart.
BASETEMP_OPTION = "--basetemp="
# Every cut's scratch directory, .scratch/release/VERSION, sits in this one.
RELEASE_SCRATCH_PARTS: tuple[str, ...] = (".scratch", "release")
# NF-2026-02429: the host suite's basetemps in a cut's scratch directory (_host_test_argv),
# the whole run's and its serial rerun's. Nothing deleted them, as deleting the whole
# run's measured 203 s, so every release leaked one: 0.13.10/b held 5.0 GB, and removing
# 0.13.*/b and br freed 46.87 GB (2026-11-25). A cut removes every other version's in the
# background (BasetempPrune).
# NF-2026-03135: a rerun of a cut finds its own, and pytest deletes an existing basetemp
# serially at its start (about 17 minutes without output, 0.13.50, 2026-12-24), so the cut
# renames them aside, to BASETEMP_ASIDE_PREFIX and a number, before each start of its host
# suite (_host_suite); the background prune, started once that suite passed, deletes what it
# renamed and every version's leftover of an interrupted prune. The prefix stays short, as
# the name b does: Windows path length.
HOST_BASETEMP = "b"
HOST_RERUN_BASETEMP = "br"
HOST_BASETEMP_DIRS: tuple[str, ...] = (HOST_BASETEMP, HOST_RERUN_BASETEMP)
BASETEMP_ASIDE_PREFIX = "bx-"
# More renamed leftovers than this in one version directory leave a basetemp where it is.
MAX_BASETEMP_ASIDE = 1000
# How long a cut's report waits for that prune: a cut that fails before its host suite
# passed starts no prune, and its renamed basetemps wait for the next cut; a prune still
# running when the report waits leaves what it has not removed to the next cut.
BASETEMP_PRUNE_JOIN_SECONDS = 60.0
MAX_BASELINE_BYTES = 1024 * 1024
MAX_BASELINE_IDS = 10_000
MAX_LINE_CHARS = 600
MAX_LISTED = 5
# More failures than this is a real break, not load, and is not rerun.
LOAD_RERUN_MAX_NODES = 25
SHORT_SUMMARY_HEADER = "short test summary info"
FAILURE_PREFIXES = ("FAILED ", "ERROR ")
# NF-2026-02220 part C: both suites run the test-impact selection since the last
# release tag (lane impact_map) or, on any fallback, the whole tests directory.
FULL_SUITE_TARGET = "tests"
LANE_IMPACT_MAP = "impact_map"
LANE_FULL_SUITE = "full_suite"
# The token in the CHANGELOG [VERSION] notes that makes a release run everything.
FULL_SUITE_MARKER = "full_suite_required"
# NF-2026-01132: the 0.13.24 and 0.13.25 cuts ran the whole suite, their selections too wide
# for one argv (1251 of 1251 and 1266 of 1266 test files), though besides a few test files
# their windows changed only the release documents and the files the bump rewrote. What only
# the release changed now stays out of the diff the selector reads (_impact_targets), and
# these test modules run in its place where they exist: they assert the live projections'
# version, the extension's EXPECTED_MCP_PACKAGE_VERSION literal among them, and the CHANGELOG
# notes of the canonical version, which metadata_check proved already. Whole files, never node
# ids: a node id that no longer exists makes an xdist run collect nothing and stop the cut.
RELEASE_TEXT_TESTS: tuple[str, ...] = (
    "tests/test_aiworkhub_vscode_repo_binding_lifecycle_b865.py",
    "tests/test_release_metadata.py",
)
# NF-2026-02314: the pytest plugin that records the map the impact_map lane reads. It
# writes the map only from a session that ran the whole configured suite, so only the
# whole-suite host run loads it (_host_test_argv): the release commit's run leaves the
# map the next cut narrows with from this cut's tag. Without it every cut fell back
# with selector_full_suite:map_missing. tests/test_release_cut.py asserts the module
# documents this opt-in.
TEST_IMPACT_RECORDER_PLUGIN = "aiworkhub.test_impact_recorder"
# NF-2026-00976: a changed path the map does not record narrows by the test modules that
# name it (referencing_tests) instead of forcing the whole suite. The scan reads every file
# under tests/ and every conftest.py above it whole; a file or a tree over these bounds is
# a scan that cannot decide, and so is a path followed through more files than the last.
REFERENCE_SCAN_MAX_FILE_BYTES = 4 * 1024 * 1024
REFERENCE_SCAN_MAX_TOTAL_BYTES = 256 * 1024 * 1024
REFERENCE_SCAN_MAX_FOLLOWED = 256
# pytest loads a conftest.py, and Python a package's __init__.py, before any test module
# under its directory, so one that names a path selects them all and is followed in turn;
# one in a directory from the repository root down to tests/ is loaded for every test.
CONFTEST = "conftest.py"
LOADED_FIRST: tuple[str, ...] = (CONFTEST, "__init__.py")
# NF-2026-00976: the rerun of a version after a failed cut resumes each suite from what
# that cut recorded in .scratch/release/VERSION (_write_resume_record): the commit the run's
# tree is described by and the node ids that failed, keyed by a digest of the run's
# inputs. The 0.13.16 rerun after a one-line fix of one failed test ran the whole suite.
RESUME_RECORD = "resume.json"
RESUME_SCHEMA_ID = "aiworkhub.release_cut.resume.v1"
MAX_RESUME_RECORD_BYTES = 1024 * 1024
LANE_RESUME = "resume"
COMMIT_ID = re.compile(r"[0-9a-f]{40}(?:[0-9a-f]{24})?")
# What pytest exits with when it cannot find a node id or a file it is given: a resumed
# run exiting so names a recorded node that is gone, so its entry is dropped. Under
# pytest-xdist (-n) the workers swallow that error and the run collects nothing, exit 5:
# measured 2026-11-27, one missing node id among valid ones ran none of them.
PYTEST_USAGE_ERROR = 4
PYTEST_NO_TESTS_COLLECTED = 5
STALE_NODE_EXITS: tuple[int, ...] = (PYTEST_USAGE_ERROR, PYTEST_NO_TESTS_COLLECTED)
# How the cut reads HEAD's commit id: the release commit's (the commit step) and, for the
# resume record entry of a cut that made none, HEAD's (ReleaseCut._head_commit).
HEAD_COMMIT_ARGS: tuple[str, ...] = ("rev-parse", "--verify", "HEAD")
# NF-2026-02865: the named reason the push and tag steps refuse with when HEAD is not the release
# commit any more (ReleaseCut._refuse_moved_head): an accept landed during the cut.
RELEASE_CUT_HEAD_MOVED = "release_cut_in_progress"
# NF-2026-01131: a resume record entry is written only once a suite run ends with a verdict,
# so the 0.13.25 cut, whose host suite an editor reload killed, restarted the ~29.6k-node
# suite from zero (35-57 min on the host, ~26 min in WSL). Every suite run, on the host and
# in WSL, loads this plugin, which appends each node's start and outcome to the record the
# run names (ReleaseCut._record_name) as the run goes. The whole-suite run names
# .scratch/release/VERSION/STEP_progress.jsonl, from which a rerun skips what a matching
# record holds as passed (ReleaseCut._carry); a narrowed or a resumed run names
# STEP_inflight.jsonl and a serial rerun STEP_rerun_inflight.jsonl, records of their own that
# no carry reads, so none of them ever touches the progress record. A stall of any run names
# the nodes its record holds as still running (_in_flight). The plugin's module and option are
# aiworkhub.release_node_progress's, the identity
# tests/test_release_cut_node_progress_resume_nf01131.py asserts.
NODE_PROGRESS_PLUGIN = "aiworkhub.release_node_progress"
NODE_PROGRESS_OPTION = "--release-node-progress"
NODE_PROGRESS_SUFFIX = "_progress.jsonl"
NODE_IN_FLIGHT_SUFFIX = "_inflight.jsonl"
NODE_RERUN_IN_FLIGHT_SUFFIX = "_rerun_inflight.jsonl"
# Where a prefix of a node id ends that a target may name: a nested node or a parametrization.
NODE_ID_CUTS = re.compile(r"::|\[")

PREFLIGHT_STEPS: tuple[str, ...] = (
    "version",
    "changelog",
    "readme",
    "worktree",
    "branch",
    "tag_free",
    "gh",
    "wsl",
    "first_contact",
    "store_snapshot",
    "private_names",
)
CUT_STEPS: tuple[str, ...] = (
    "bump",
    "metadata_check",
    "host_tests",
    "package",
    "commit",
    "wsl_tests",
    "first_contact_replay",
    "receipt",
    "store_check",
    "push",
)
# NF-2026-03219, NF-2026-03197: the push step pushes main alone. ci-watch reads the CI of the
# pushed commit until it settles; only a green one is tagged (tag), the tag pushed alone
# (push-tag) and its GitHub Release awaited (release-watch). A red CI fails ci-watch before
# any tag exists, so VERSION stays free for the rerun after a fix on main.
CI_WATCH_STEP = "ci-watch"
TAG_STEP = "tag"
PUSH_TAG_STEP = "push-tag"
RELEASE_WATCH_STEP = "release-watch"
WATCH_STEPS: tuple[str, ...] = (CI_WATCH_STEP, TAG_STEP, PUSH_TAG_STEP, RELEASE_WATCH_STEP)
STEPS: tuple[str, ...] = PREFLIGHT_STEPS + CUT_STEPS + WATCH_STEPS
# The steps that run only with --push; without it each one is a named skip.
PUSH_ONLY_STEPS: tuple[str, ...] = ("gh", "push", CI_WATCH_STEP, PUSH_TAG_STEP, RELEASE_WATCH_STEP)
# NF-2026-03197: from the receipt on the release commit exists, and a failed step is continued
# at on a rerun of the same command (ReleaseCut._continuation) from this record in the
# version's scratch directory: the release commit, the VSIX's digest and the tail steps done.
TAIL_STEPS: tuple[str, ...] = STEPS[STEPS.index("receipt") :]
CONTINUATION_RECORD = "continuation.json"
CONTINUATION_SCHEMA_ID = "aiworkhub.release_cut.continuation.v1"
MAX_CONTINUATION_RECORD_BYTES = 64 * 1024
CI_WATCH_DEFAULT_MINUTES = 90.0
CI_WATCH_POLL_SECONDS = 60.0
# Excerpt lines the recipe reads per failed job, and one ``gh`` read (auth status, release view).
CI_WATCH_MAX_LINES = 60
CI_WATCH_GH_TIMEOUT_SECONDS = 120.0

# The first_contact_replay step: this checkout's canary replays each tracked baseline against
# a local clone of its corpus (docs/FIRST_CONTACT_CANARY.md); first_contact checks both first.
FIRST_CONTACT_SCRIPT = "scripts/first_contact_canary.py"
FIRST_CONTACT_BASELINE_PARTS = ("scripts", "first_contact_baselines")
FIRST_CONTACT_SOURCE_PARTS = (".aiworkhub", "runtime", "first_contact", "sources")
# A corpus id becomes one directory name, so it may not carry a separator or a leading dot.
FIRST_CONTACT_CORPUS_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")
# NF-2026-03193: a replay child is watched for progress as a suite run is (run_subprocess): it
# is ended only once it printed nothing new for STALL_BUDGET_SECONDS, and its failure names the
# corpus. A cold index of the largest tracked corpus measured 154 s, well inside that. A passed
# replay leaves a verdict per corpus (FIRST_CONTACT_VERDICT_SCHEMA_ID), keyed by the tree and the
# corpus digest, so a retry repeats only the corpora without one.
FIRST_CONTACT_VERDICT_SUFFIX = ".verdict.json"
FIRST_CONTACT_VERDICT_SCHEMA_ID = "aiworkhub.release_cut.first_contact_verdict.v1"
# NF-2026-03193: what the bump step records in the version's scratch directory; a run that stopped
# between the bump and the commit undoes it before its first step (_undo_stopped_bump).
BUMP_RECORD_NAME = "bump_record.json"
BUMP_RECORD_SCHEMA_ID = "aiworkhub.release_cut.bump_record.v1"
# NF-2026-03138: an untracked --allow-dirty path is hashed in reads of at most this many bytes.
UNTRACKED_HASH_CHUNK_BYTES = 1 << 20


@dataclass(frozen=True)
class Completed:
    """One finished command: its exit code and decoded output."""

    returncode: int
    stdout: str = ""
    stderr: str = ""

    @property
    def output(self) -> str:
        return "\n".join(part for part in (self.stdout, self.stderr) if part)


class Runner(Protocol):
    """Runs one argv list, never a shell string, to completion."""

    def __call__(
        self,
        argv: Sequence[str],
        *,
        cwd: Path,
        env: Mapping[str, str] | None = None,
        timeout: float | None = None,
    ) -> Completed: ...


def _is_wsl(program: str) -> bool:
    """``wsl``, ``wsl.exe`` or a path to it; PureWindowsPath splits on both separators."""

    return PureWindowsPath(program).stem.casefold() == "wsl"


def _decode(raw: bytes | None, *, wsl: bool) -> str:
    """Captured output as UTF-8 with every byte kept, NULs included.

    ``git status -z`` separates its records with NULs, so they must survive.
    Only wsl.exe output drops them: wsl.exe writes its own errors in UTF-16LE,
    and without the NULs those stay readable. No WSL command of the cut
    prints a NUL-separated record.
    """

    if not raw:
        return ""
    return (raw.replace(b"\x00", b"") if wsl else raw).decode("utf-8", "replace")


_SHA256_HEX = re.compile(r"[0-9a-f]{64}")


def _is_relative_path(rel: str) -> bool:
    """Whether ``rel`` names a path inside the repository: relative, no parent step, no drive."""

    posix, windows = PurePosixPath(rel), PureWindowsPath(rel)
    return (
        bool(rel)
        and not posix.is_absolute()
        and ".." not in posix.parts
        and not windows.drive
        and not windows.root
    )


def _bump_relative(root: Path, item: object) -> str | None:
    """``item`` as a repository-relative posix path, or None when it names none."""

    path = Path(str(item))
    if path.is_absolute():
        try:
            path = path.relative_to(root)
        except ValueError:
            return None
    rel = path.as_posix()
    return rel if _is_relative_path(rel) else None


def _file_digest(path: Path) -> str | None:
    """The sha256 of a file's bytes; None when it cannot be read."""

    try:
        return hashlib.sha256(path.read_bytes()).hexdigest()
    except OSError:
        return None


def _write_json_atomic(path: Path, payload: Mapping[str, Any]) -> None:
    """Write ``payload`` to ``path`` through a temporary file, so no reader sees half of it."""

    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(path.name + ".tmp")
    temp.write_text(json.dumps(payload, sort_keys=True), encoding="utf-8")
    os.replace(temp, path)


def _read_bump_record(path: Path, version: str) -> tuple[dict[str, Any] | None, str]:
    """The bump record of ``version`` at ``path``, or None with why it cannot be used.

    Bounded like a resume record (MAX_RESUME_RECORD_BYTES). Every recorded path must be a
    repository-relative path and every digest a sha256; anything else refuses the whole record.
    """

    try:
        raw = path.read_bytes()
    except OSError as exc:
        return None, f"unreadable:{type(exc).__name__}"
    if len(raw) > MAX_RESUME_RECORD_BYTES:
        return None, f"over_{MAX_RESUME_RECORD_BYTES}_bytes"
    try:
        payload = json.loads(raw)
    except (ValueError, RecursionError):
        return None, "invalid_json"
    if not isinstance(payload, dict) or payload.get("schema_id") != BUMP_RECORD_SCHEMA_ID:
        return None, "schema_mismatch"
    if payload.get("version") != version or not _is_commit_id(payload.get("head")):
        return None, "version_or_head_invalid"
    files = payload.get("files")
    if not isinstance(files, dict):
        return None, "files_invalid"
    for rel, digest in files.items():
        if not _is_relative_path(rel) or not isinstance(digest, str):
            return None, f"entry_invalid:{rel!r}"
        if _SHA256_HEX.fullmatch(digest) is None:
            return None, f"entry_invalid:{rel!r}"
    return payload, ""


def run_subprocess(
    argv: Sequence[str],
    *,
    cwd: Path,
    env: Mapping[str, str] | None = None,
    timeout: float | None = None,
) -> Completed:
    """The real runner: an argv list, no shell, no stdin, output captured.

    A suite run, the one command that hands pytest a basetemp (_pytest_basetemp), is
    watched for progress and ended with its whole process tree once it stalls
    (_run_watched), and so is a first-contact replay (FIRST_CONTACT_SCRIPT), on its output alone
    (NF-2026-03193); every other command runs as it always did.
    """

    command = list(argv)
    wsl = _is_wsl(command[0])
    basetemp = _pytest_basetemp(command)
    # PATHEXT lookup: on Windows ``npm`` is npm.cmd, which a bare name misses.
    command[0] = shutil.which(command[0]) or command[0]
    try:
        if basetemp is not None or FIRST_CONTACT_SCRIPT in command:
            return _run_watched(
                command, cwd=cwd, env=env, timeout=timeout, wsl=wsl, basetemp=basetemp
            )
        done = subprocess.run(
            command,
            cwd=cwd,
            env=None if env is None else dict(env),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        stderr = f"{_decode(exc.stderr, wsl=wsl)}\ntimed out after {timeout} s"
        return Completed(-1, _decode(exc.stdout, wsl=wsl), stderr)
    except OSError as exc:
        return Completed(-1, "", f"cannot run {argv[0]}: {exc}")
    stdout, stderr = _decode(done.stdout, wsl=wsl), _decode(done.stderr, wsl=wsl)
    return Completed(done.returncode, stdout, stderr)


def _pytest_basetemp(argv: Sequence[str]) -> str | None:
    """The basetemp a suite run hands pytest, which makes run_subprocess watch the run.

    A host suite run passes it as one argv token (_host_test_argv), a WSL one as a token
    of the ``sh -c`` script _wsl_in wraps _wsl_test_command in. No other command of the
    cut passes it, and for those this answers None.
    """

    return _suite_option(argv, BASETEMP_OPTION)


def _suite_option(argv: Sequence[str], prefix: str) -> str | None:
    """What the last ``prefix`` token of a suite run's pytest command holds after it.

    A host run's tokens are its argv; a WSL run's are those of the ``sh -c`` script
    _wsl_in wraps _wsl_test_command in, and a script that does not split holds none.
    """

    tokens = list(argv)
    if tokens and _is_wsl(tokens[0]) and "-c" in tokens[:-1]:
        try:
            tokens = shlex.split(tokens[-1])
        except ValueError:  # not a script _wsl_guarded_script built
            return None
    found = [token[len(prefix) :] for token in tokens if token.startswith(prefix)]
    return found[-1] if found else None


def _record_of(argv: Sequence[str], cwd: Path) -> Path | None:
    """The progress record a suite run names with NODE_PROGRESS_OPTION, under ``cwd``.

    A host run's path as given, relative to its ``cwd``; a WSL run's /mnt/ path read as the
    same file under ``cwd``, the repository root, by its RELEASE_SCRATCH_PARTS/VERSION/NAME
    tail (NF-2026-01131). None for a run naming none, and for a WSL path of another shape.
    """

    value = _suite_option(argv, f"{NODE_PROGRESS_OPTION}=")
    if not value:
        return None
    if _is_wsl(argv[0]):
        parts = PurePosixPath(value).parts
        tail = parts[-4:]
        if len(parts) < 5 or ".." in parts or tail[:2] != RELEASE_SCRATCH_PARTS:
            return None
        return cwd.joinpath(*tail)
    return cwd / value


def _in_flight(argv: Sequence[str], cwd: Path) -> list[str]:
    """The nodes a suite run's progress record holds as started and not finished.

    A record that cannot be read whole names nothing, and nothing here raises.
    """

    path = _record_of(argv, cwd)
    if path is None:
        return []
    try:
        record, _why = _node_progress().read_record(path)
    except Exception:  # a stalled run's diagnosis never changes how it is reported
        return []
    return list(record.in_flight) if record is not None else []


def _stacks_of(argv: Sequence[str], cwd: Path) -> tuple[str, ...]:
    """NF-2026-03413: the names of the non-empty stack files beside a suite run's record."""

    path = _record_of(argv, cwd)
    if path is None:
        return ()
    try:
        return tuple(_node_progress().stack_files(path))
    except Exception:  # a stalled run's diagnosis never changes how it is reported
        return ()


def _run_watched(
    command: list[str],
    *,
    cwd: Path,
    env: Mapping[str, str] | None,
    timeout: float | None,
    wsl: bool,
    basetemp: str | None,
) -> Completed:
    """One suite run to its end, unless it stops making progress (NF-2026-02312).

    Progress is captured output that grew or, on this host, a test directory that the
    last look did not find under the run's basetemp (_basetemp_scan); a write inside a
    test directory that already exists, a leaked writer's included, is none
    (NF-2026-01097). A WSL run's basetemp lies on the Linux filesystem, so there the
    output alone tells. A run with neither
    for STALL_BUDGET_SECONDS has its whole process tree ended (_ProcessTree) and answers
    exit -1 with a last stderr line naming how long it stalled and the tests still
    running: the nodes its progress record holds as started and not finished
    (NF-2026-01131), else the basetemp entries touched last. Past ``timeout`` it ends the same
    way and answers as the plain runner does. A run that ends by itself answers exactly
    what it exited with and printed, and what it left running is ended.
    """

    watched = None if wsl or basetemp is None else cwd / basetemp
    drains: list[_Drain] = []
    verdict: tuple[str, float] | None = None
    # NF-2026-01195: the suite starts below normal priority (one owner: validation_stall)
    # so the interactive MCP server and dashboard reader keep their CPU share.
    priority = _src_module("aiworkhub.validation_stall")
    with subprocess.Popen(
        command,
        cwd=cwd,
        env=None if env is None else dict(env),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        start_new_session=True,  # POSIX: the child leads a process group; unused on Windows
        creationflags=priority.background_creationflags(),  # Windows only; 0 on POSIX
    ) as proc:
        priority.lower_background_priority(proc.pid)  # POSIX only, best effort
        tree = _ProcessTree(proc)
        try:
            drains.append(_Drain(proc.stdout))
            drains.append(_Drain(proc.stderr))
            verdict = _watch(proc, drains, watched, timeout)
        finally:
            tree.end()
            for name, drain in zip(("stdout", "stderr"), drains):
                if not drain.finish(PIPE_DRAIN_SECONDS):
                    # Something the tree did not reach still holds this pipe, and closing
                    # it under the blocked read could hang, so the read keeps the stream.
                    setattr(proc, name, None)
        returncode = proc.wait()
    out, err = drains[0].data, drains[1].data
    if verdict is None:
        return Completed(returncode, _decode(out, wsl=wsl), _decode(err, wsl=wsl))
    kind, seconds = verdict
    if kind == "timeout":
        raise subprocess.TimeoutExpired(command, seconds, output=out, stderr=err)
    # NF-2026-03413: the WSL run's stall line stays as it is; its stack files are not named.
    stacks = () if wsl else _stacks_of(command, cwd)
    line = _stall_line(
        seconds, watched, basetemp, tree.reach, _in_flight(command, cwd), stacks
    )
    return Completed(-1, _decode(out, wsl=wsl), f"{_decode(err, wsl=wsl)}\n{line}")


def _watch(
    proc: subprocess.Popen[bytes],
    drains: Sequence[_Drain],
    watched: Path | None,
    timeout: float | None,
) -> tuple[str, float] | None:
    """Wait for ``proc``: None once it exits, else why the runner has to end it.

    ``("timeout", timeout)`` once ``timeout`` passed, ``("stall", seconds)`` once the
    output did not grow and no test directory appeared that the last look lacked
    (_progress) for STALL_BUDGET_SECONDS. One look comes every STALL_POLL_SECONDS, and
    between looks the wait blocks.
    """

    started = last = time.monotonic()
    output, tests = _progress(drains, watched)
    while True:
        wait = STALL_POLL_SECONDS
        if timeout is not None:
            wait = max(0.0, min(wait, started + timeout - time.monotonic()))
        try:
            proc.wait(timeout=wait)
            return None
        except subprocess.TimeoutExpired:
            pass
        now = time.monotonic()
        if timeout is not None and now - started >= timeout:
            return "timeout", timeout
        grown, current = _progress(drains, watched)
        # A new name is progress; a directory pytest removed is not, so neither is a
        # look that only lost names.
        if grown != output or not current <= tests:
            last = now
        output, tests = grown, current
        if now - last >= STALL_BUDGET_SECONDS:
            return "stall", now - last


def _progress(
    drains: Sequence[_Drain], watched: Path | None
) -> tuple[int, frozenset[str]]:
    """What one look compares: the output bytes so far and the run's test directories."""

    tests = frozenset() if watched is None else _basetemp_scan(watched)[0]
    return sum(drain.size for drain in drains), tests


# NF-2026-03413: at most this many of a stalled run's stack files are named on its stall line.
STACK_FILES_NAMED = 3


def _stall_line(
    seconds: float,
    watched: Path | None,
    basetemp: str | None,
    reach: str,
    in_flight: Sequence[str] = (),
    stacks: Sequence[str] = (),
) -> str:
    """A stalled suite run's last stderr line: how long, what was ended, what ran last.

    What ran last is the nodes the run's progress record holds as started and not finished
    (_in_flight, NF-2026-01131); without them, on this host, the basetemp entries touched
    last, the line it always was. A process still collecting past its bound left stack files
    beside its record (_stacks_of, NF-2026-03413): they are named after that line, at most
    STACK_FILES_NAMED of them, and a stall with none reads exactly as before.
    """

    flight = f"; in flight: {_listing(in_flight)}" if in_flight else ""
    if basetemp is None:
        # NF-2026-03193: a first-contact replay has no basetemp, only its output to watch.
        text = f"stalled {seconds:.0f} s (no new output), {reach}"
    elif watched is None:
        text = (
            f"stalled {seconds:.0f} s (no new output; the WSL basetemp {basetemp} is not "
            f"visible from this host), {reach}{flight}"
        )
    elif in_flight:
        text = (
            f"stalled {seconds:.0f} s (no new output, no new test directory), {reach}{flight}"
        )
    else:
        touched = _basetemp_scan(watched)[1]
        text = (
            f"stalled {seconds:.0f} s (no new output, no new test directory), {reach}; "
            f"last touched: {_listing(touched) if touched else 'nothing under the basetemp'}"
        )
    if not stacks:
        return text
    return f"{text}; stacks: {_listing(stacks[:STACK_FILES_NAMED])}"


def _listed(directory: str | Path, limit: int) -> list[os.DirEntry[str]]:
    """At most ``limit`` entries of ``directory``; none when it is absent or unreadable."""

    try:
        with os.scandir(directory) as entries:
            return list(itertools.islice(entries, max(0, limit)))
    except OSError:
        return []


def _mtime_ns(entry: os.DirEntry[str]) -> int | None:
    try:
        return entry.stat(follow_symlinks=False).st_mtime_ns
    except OSError:
        return None


def _basetemp_scan(basetemp: Path) -> tuple[frozenset[str], list[str]]:
    """The test directories one look finds under ``basetemp``, and what ran last.

    pytest makes a test's directory as the test starts and names it after the test:
    ``test_x0`` directly under the basetemp in a serial run, ``popen-gwN/test_x0`` under
    xdist, one XDIST_WORKER_DIR_PREFIX directory per worker. The first answer names those
    directories, and only a name the last look lacked is progress (_watch): whatever a
    test, or a writer it leaked, does inside a directory that already exists changes no
    name (NF-2026-01097). The second lists what each top-level entry stands for, its
    newest child by mtime or itself when it has none, newest first: under xdist, every
    worker's latest test. Two levels and STALL_SCAN_MAX_ENTRIES bound one look, and an
    absent or unreadable entry adds nothing, so it never counts as progress.
    """

    tests: set[str] = set()
    left = STALL_SCAN_MAX_ENTRIES
    picks: list[tuple[int, str]] = []
    tops = _listed(basetemp, left)
    left -= len(tops)
    for top in tops:
        stamp = _mtime_ns(top)
        if stamp is None:
            continue
        try:
            # is_junction: a Windows junction is no symlink to is_dir, and leads elsewhere.
            nested = left > 0 and top.is_dir(follow_symlinks=False) and not top.is_junction()
        except OSError:
            nested = False
        worker = top.name.startswith(XDIST_WORKER_DIR_PREFIX)
        if not worker:
            tests.add(top.name)
        pick: tuple[int, str] | None = None
        if nested:
            children = _listed(top.path, left)
            left -= len(children)
            for child in children:
                child_stamp = _mtime_ns(child)
                if child_stamp is None:
                    continue
                name = f"{top.name}/{child.name}"
                if worker:
                    tests.add(name)
                candidate = (child_stamp, name)
                pick = candidate if pick is None else max(pick, candidate)
        if pick is None:
            pick = (stamp, top.name)
        picks.append(pick)
    picks.sort(key=lambda item: (-item[0], item[1]))
    return frozenset(tests), [name for _stamp, name in picks]


class _Drain:
    """One output pipe of a suite run, read to its end on a daemon thread.

    ``size`` counts the bytes read so far, the output half of the watchdog's progress.
    The thread reads the descriptor itself, never through the stream's buffer, whose
    lock a read that a surviving writer blocks would hold against any close.
    """

    def __init__(self, stream: IO[bytes] | None) -> None:
        self._chunks: list[bytes] = []
        self.size = 0
        self._thread = threading.Thread(target=self._read, args=(stream,), daemon=True)
        self._thread.start()

    def _read(self, stream: IO[bytes] | None) -> None:
        if stream is None:
            return
        with contextlib.suppress(OSError, ValueError):
            descriptor = stream.fileno()
            while chunk := os.read(descriptor, PIPE_READ_BYTES):
                self._chunks.append(chunk)
                self.size += len(chunk)

    def finish(self, grace: float) -> bool:
        """Wait up to ``grace`` s for the pipe to close; False while something holds it."""

        self._thread.join(grace)
        return not self._thread.is_alive()

    @property
    def data(self) -> bytes:
        return b"".join(self._chunks)


def _print_flushed(line: str) -> None:
    """Print one line on stdout and flush it at once; every line the cut prints comes here.

    Redirected to a file, stdout is block-buffered: the 0.13.3 cut's log stayed
    empty for the ~55 min it hung in host_tests, so nobody could tell which step
    it was in before it was killed. Flushed, the log names the step that runs.
    """

    print(line, flush=True)


def _kill_on_close_job(process: Callable[[Any], Any]) -> tuple[Any, str]:
    """A fresh kill-on-close Job Object holding the process ``process(kernel32)`` answers.

    Answers ``(job, "")``, else ``(None, "STEP failed (GetLastError N)")`` with the job
    closed again; nothing here raises. Every child and grandchild a member starts later
    joins the job as well, and closing its last handle makes the kernel end them all.
    ``process`` is asked only once the job is ready. Windows only: callers check
    ``os.name`` first. The cut's one job mechanism (NF-2026-02208): the cut binds
    itself with it, and the stall watchdog binds each suite run (_ProcessTree).
    """

    kernel32 = ctypes.windll.kernel32
    step, job, detail = "load", None, ""
    try:
        import ctypes.wintypes as wintypes

        kernel32.GetLastError.argtypes = []
        kernel32.GetLastError.restype = wintypes.DWORD
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel32.CloseHandle.restype = wintypes.BOOL
        kernel32.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
        kernel32.CreateJobObjectW.restype = wintypes.HANDLE
        kernel32.SetInformationJobObject.argtypes = [
            wintypes.HANDLE,
            ctypes.c_int,
            ctypes.c_void_p,
            wintypes.DWORD,
        ]
        kernel32.SetInformationJobObject.restype = wintypes.BOOL
        kernel32.GetCurrentProcess.argtypes = []
        kernel32.GetCurrentProcess.restype = wintypes.HANDLE
        kernel32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
        kernel32.AssignProcessToJobObject.restype = wintypes.BOOL
        layouts = _load_sibling("windows_job_structures", REPO_ROOT / "src" / "aiworkhub")
        info = layouts.JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
        info.BasicLimitInformation.LimitFlags = 0x00002000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        step = "create"
        job = kernel32.CreateJobObjectW(None, None)
        if job:
            step = "set information"
            # Class 9 is JobObjectExtendedLimitInformation.
            if kernel32.SetInformationJobObject(job, 9, ctypes.byref(info), ctypes.sizeof(info)):
                step = "assign"
                if kernel32.AssignProcessToJobObject(job, process(kernel32)):
                    return job, ""
    except Exception as exc:  # whatever the load or a kernel call throws, the caller goes on
        detail = f", {type(exc).__name__}"
    code = kernel32.GetLastError()  # read before CloseHandle overwrites it
    if job:
        kernel32.CloseHandle(job)
    return None, f"{step} failed (GetLastError {code}{detail})"


def _bind_children_to_this_process() -> bool:
    """Enter a fresh kill-on-close Job Object, so the kernel ends the cut's tree with it.

    Every later child and grandchild inherits the job, whatever ends this process.
    The cut binds itself, not each child: the interpreter can already sit inside a
    launcher job that lets its children break away silently, and only an innermost
    job without breakaway keeps them. On success the job handle stays open until the
    process ends, because closing it would end the cut. A failed step prints one
    line and the cut goes on unbound; nothing here raises.

    The WSL side was measured to need no code: killing wsl.exe ended its whole Linux
    session within one second, so the job that ends wsl.exe ends the Linux side.
    A POSIX host is not covered: there this returns False and binds nothing.
    """

    if os.name != "nt":
        return False
    job, failure = _kill_on_close_job(lambda kernel32: kernel32.GetCurrentProcess())
    if job:
        return True
    _print_flushed(
        f"warning child_lifetime: {failure}, "
        "so a stopped cut can leave its child processes behind"
    )
    return False


class _ProcessTree:
    """A suite run's child and every process it starts, ended together by ``end``.

    On Windows the child joins a kill-on-close Job Object of its own, the NF-2026-02208
    mechanism (_kill_on_close_job), as soon as it starts, long before pytest starts a
    worker. That job nests inside the cut's, so closing it ends the child, its xdist
    workers and, through wsl.exe, the Linux side while the cut goes on. On POSIX, where
    NF-2026-02208 binds nothing, start_new_session made the child lead a process group,
    which one SIGKILL ends. ``reach`` names what ``end`` ends, a failed bind included;
    ``end`` never raises.
    """

    def __init__(self, proc: subprocess.Popen[bytes]) -> None:
        self._proc = proc
        self._job: Any = None
        self.reach = "process tree ended"
        if os.name == "nt":
            # Popen's own handle from CreateProcess: full access, and it pins the pid.
            handle = getattr(proc, "_handle", None)
            self._job, failure = _kill_on_close_job(lambda _kernel32: handle)
            if not self._job:
                self.reach = f"process ended, not its unbound tree ({failure})"

    def end(self) -> None:
        """End what still runs: a stalled tree, or whatever a finished run left behind."""

        if self._job:
            job, self._job = self._job, None
            # The job's only handle: closing it makes the kernel end every process in it.
            with contextlib.suppress(Exception):
                ctypes.windll.kernel32.CloseHandle(job)
        elif sys.platform != "win32" and self._proc.returncode is None:
            # Only an unreaped leader pins the group id; after a reap it could be reused.
            with contextlib.suppress(OSError):
                os.killpg(self._proc.pid, signal.SIGKILL)
        with contextlib.suppress(OSError):
            self._proc.kill()


@dataclass(frozen=True)
class Host:
    """What a cut touches beyond its own logic; the tests inject every part."""

    root: Path
    runner: Runner
    python: str
    cpu_count: int | None
    env: Mapping[str, str]
    is_windows: bool
    out: Callable[[str], None]
    # Asked (root, base) when a test injects one; else test_impact_select.select_tests,
    # which also takes the pathspec _impact_targets scopes the diff with.
    impact_selector: Callable[[Path, str], Any] | None = None
    # What removes an earlier version's basetemp (BasetempPrune): shutil.rmtree, which a
    # test replaces with one that fails.
    rmtree: Callable[..., Any] = shutil.rmtree
    # NF-2026-03219, what the ci-watch step reads time and CI state with: asked (ref) when a
    # test injects one, else the recipe aiworkhub.recipes.ci_failures.collect; the clock
    # and the sleep between two polls, which a test replaces so none waits.
    ci_collector: Callable[[str], dict[str, Any]] | None = None
    clock: Callable[[], float] = time.monotonic
    sleep: Callable[[float], None] = time.sleep

    @classmethod
    def current(cls) -> Host:
        return cls(
            root=REPO_ROOT,
            runner=run_subprocess,
            python=sys.executable,
            cpu_count=os.cpu_count(),
            env=dict(os.environ),
            is_windows=os.name == "nt",
            out=_print_flushed,
        )


@dataclass(frozen=True)
class Options:
    version: str
    dry_run: bool = False
    push: bool = False
    skip_wsl: bool = False
    skip_first_contact: bool = False
    wsl_baseline: Path | None = None
    allow_dirty: tuple[str, ...] = ()
    wsl_python: str = WSL_PYTHON
    full_suite: bool = False
    key_shapes_allowed: bool = False
    # NF-2026-03219, NF-2026-03197: how long ci-watch follows the pushed commit's CI and
    # release-watch its GitHub Release; with --push it must be above 0 (_refused_unseen_tag).
    ci_watch_minutes: float = CI_WATCH_DEFAULT_MINUTES


@dataclass(frozen=True)
class StepResult:
    name: str
    status: str  # ok | failed | skipped | planned | not_run
    detail: str

    def to_dict(self) -> dict[str, str]:
        return {"name": self.name, "status": self.status, "detail": self.detail}


class StepFailed(Exception):
    """Stops the cut; the message is the step's one-line reason."""


class StepSkipped(Exception):
    """The step does not apply to this cut; the message says why."""


def host_test_workers(cpu_count: int | None) -> int:
    """xdist workers for the host suite: os.cpu_count() less at least a quarter of it."""

    cores = max(1, int(cpu_count or 1))
    return max(1, cores - max(1, math.ceil(cores * HOST_TEST_HEADROOM_FRACTION)))


def _xdist_flag(workers: int) -> str:
    # A single xdist worker only puts a controller in front of a serial run.
    return str(workers) if workers > 1 else "0"


def _wsl_guarded_script(directory: PurePosixPath, inner: Sequence[str]) -> str:
    """``sh -c`` text that enters ``directory`` or exits 97, then execs ``inner``.

    Unguarded, a directory WSL cannot enter leaves the command in ~; every
    token is shell-quoted, so the script is built from data, never from a shell
    string a caller wrote.
    """

    guard = f"cd -- {shlex.quote(str(directory))} || exit {WSL_CD_FAILED}"
    return f"{guard}; exec {shlex.join(inner)}"


def _wsl_shim_names() -> tuple[str, ...]:
    """The provider CLI names a WSL suite run shims: every command an adapter resolves on
    PATH (runtime_adapters.ADAPTER_EXECUTABLES, this interpreter excluded, as a shim of it
    would end the run) and WSL_EXTRA_SHIM_NAMES."""

    executables = _src_module("aiworkhub.runtime_adapters").ADAPTER_EXECUTABLES.values()
    return tuple(sorted({*executables, *WSL_EXTRA_SHIM_NAMES} - {sys.executable}))


def _wsl_shimmed(
    directory: PurePosixPath, names: Sequence[str], inner: Sequence[str]
) -> list[str]:
    """``inner`` run with a failing shim of each of ``names`` first on PATH.

    ``directory`` and ``inner`` are positional arguments of the ``sh -c`` script, so $PATH
    expands in WSL and inner's tokens stay tokens of the guarded script, where
    _suite_option reads them. The shims are written again before every run; one that
    cannot be written ends the command with WSL_SHIM_FAILED before ``inner`` starts.
    """

    failed = f"|| exit {WSL_SHIM_FAILED}"
    script = (
        f'd=$1; shift; mkdir -p -- "$d" {failed}; '
        f"for n in {shlex.join(names)}; do "
        f"printf '%s\\n' {shlex.join(WSL_SHIM_LINES)} > \"$d/$n\" "
        f'&& chmod +x "$d/$n" {failed}; done; '
        'PATH="$d:$PATH"; export PATH; exec "$@"'
    )
    return ["sh", "-c", script, "sh", str(directory), *inner]


def _summary_node_id(line: str) -> str | None:
    """The node id on one ``FAILED``/``ERROR`` short-summary line, else None."""

    prefix = next((p for p in FAILURE_PREFIXES if line.startswith(p)), None)
    if prefix is None:
        return None
    rest = line[len(prefix) :]
    depth = 0
    for index, char in enumerate(rest):
        if char == "[":
            depth += 1
        elif char == "]" and depth:
            depth -= 1
        elif not depth and rest.startswith(" - ", index):
            rest = rest[:index]
            break
    return rest.strip() or None


def failing_node_ids(output: str) -> list[str]:
    """Every distinct node id of pytest's short test summary, in order.

    Only lines after the summary header count, so a test that prints "FAILED"
    into its captured output is not taken for a failure. Unlike
    aiworkhub.recipes.posix_replay.parse_failing, a report capped at 50 ids of
    300 characters, nothing is capped: a baseline comparison needs every id
    intact.
    """

    lines = output.splitlines()
    headers = [index for index, line in enumerate(lines) if SHORT_SUMMARY_HEADER in line]
    if not headers:
        return []
    found: dict[str, None] = {}
    for line in lines[headers[-1] + 1 :]:
        node = _summary_node_id(line)
        if node is not None:
            found.setdefault(node, None)
    return list(found)


def _rerunnable(nodes: Sequence[str]) -> bool:
    """Whether one serial rerun of these suite-reported ids may go to pytest.

    The ids are parsed from suite output and become pytest arguments, so each
    must name a test under tests/. Only the path before "::" is checked: a
    parametrize id after it may hold anything.
    """

    def under_tests(path: str) -> bool:
        parts = path.split("/")
        return parts[0] == "tests" and ".." not in parts and "\\" not in path

    return bool(nodes) and len(nodes) <= LOAD_RERUN_MAX_NODES and all(
        under_tests(node.partition("::")[0]) for node in nodes
    )


def load_wsl_baseline(path: Path) -> frozenset[str]:
    """Known WSL failures: one node id, or one pasted FAILED/ERROR line, per line.

    Blank lines and ``#`` comments are skipped. An unreadable, oversized or
    non-UTF-8 file refuses the cut instead of silently emptying the baseline.
    """

    try:
        with path.open("rb") as handle:
            raw = handle.read(MAX_BASELINE_BYTES + 1)
    except OSError as exc:
        raise ValueError(f"WSL baseline {path} is unreadable: {exc.strerror or exc}") from exc
    if len(raw) > MAX_BASELINE_BYTES:
        raise ValueError(f"WSL baseline {path} is larger than {MAX_BASELINE_BYTES} bytes")
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise ValueError(f"WSL baseline {path} is not UTF-8") from exc
    nodes: set[str] = set()
    for line in text.splitlines():
        entry = line.strip()
        if entry and not entry.startswith("#"):
            nodes.add(_summary_node_id(entry) or entry)
    if len(nodes) > MAX_BASELINE_IDS:
        raise ValueError(f"WSL baseline {path} lists more than {MAX_BASELINE_IDS} node ids")
    return frozenset(nodes)


def referencing_tests(
    root: Path,
    paths: Sequence[str],
    is_test_module: Callable[[str], bool],
    *,
    workers: int = 1,
    unreferenced_ok: bool = False,
) -> tuple[dict[str, tuple[str, ...]], str]:
    """NF-2026-00976: the test modules under tests/ that reference or load each of ``paths``.

    The recorded map has no edges for these paths (one forced the 0.13.16 cut's whole
    suite: host 23 min, WSL 26 min), so the text of tests/ stands in for them, every file
    read whole and in path order (_test_tree_sources): a path literal ends in the file
    name, and an import, a module spec or ``-m`` names a Python module's stem, a package's
    directory for its ``__init__``/``__main__`` (_reference_needle), each matched as a
    whole word. A test module naming a path is selected; a conftest.py or package
    __init__.py naming it selects every test module under its directory, which loads it
    first; and each of them, like any other Python file under tests/ (a helper or fixture
    module) naming it, is followed in turn, so whatever names that file, its module or its
    package is selected too.

    Returns ``(tests, "")`` with each test's reasons, or ``({}, reason)``:
    ``impact_map_unmapped:PATH`` for the first path no test module is selected through,
    and ``impact_map_unmapped_undecided:PATH:WHY`` when the scan cannot tell which tests
    load it: the tree holds a link or cannot be listed, a file cannot be read whole within
    REFERENCE_SCAN_MAX_FILE_BYTES, they hold more than REFERENCE_SCAN_MAX_TOTAL_BYTES, a
    conftest.py or __init__.py every test loads names the path or a file it is followed
    to (``every_test_loads:FILE``), so does a file that is not Python
    (``named_outside_python:FILE``), or a path is followed through more than
    REFERENCE_SCAN_MAX_FOLLOWED files. Either answer is the caller's whole suite.

    ``unreferenced_ok`` (NF-2026-03403, a changed test module: no other test need name it)
    answers a path no test names with no test for it instead of ``impact_map_unmapped``; the
    undecided answers stay. Shared by the host cut only; the WSL suite is out of scope.
    """

    sources, unreadable = _test_tree_sources(root, workers)
    if unreadable:
        return {}, f"impact_map_unmapped_undecided:{paths[0] if paths else ''}:{unreadable}"
    modules = [relative for relative in sources if is_test_module(relative)]
    picked: dict[str, set[str]] = {}
    for path in paths:
        selected = False
        pending, followed = [path], {path}
        while pending:
            target = pending.pop(0)
            needle = _reference_needle(target)
            pattern = re.compile(rf"(?<![A-Za-z0-9_]){re.escape(needle)}(?![A-Za-z0-9_])")
            for relative, text in sources.items():
                # ``in`` first: far cheaper than the regex, which needs the needle anyway.
                if relative == target or needle not in text or not pattern.search(text):
                    continue
                name = relative.rsplit("/", 1)[-1]
                folder = relative[: -len(name)]
                why = ""
                if not name.endswith(".py"):
                    # Data a test reads or a script it runs: no text says which test does.
                    why = f"named_outside_python:{relative}"
                elif name in LOADED_FIRST and f"{FULL_SUITE_TARGET}/".startswith(folder):
                    why = f"every_test_loads:{relative}"
                if why:
                    return {}, f"impact_map_unmapped_undecided:{path}:{why}"
                if name in LOADED_FIRST:
                    under = [module for module in modules if module.startswith(folder)]
                    for test in under:
                        picked.setdefault(test, set()).add(f"{relative}:references:{target}")
                    selected = selected or bool(under)
                elif is_test_module(relative):
                    picked.setdefault(relative, set()).add(f"references:{target}")
                    selected = True
                if relative not in followed:
                    if len(followed) > REFERENCE_SCAN_MAX_FOLLOWED:
                        why = f"followed_over_{REFERENCE_SCAN_MAX_FOLLOWED}_files"
                        return {}, f"impact_map_unmapped_undecided:{path}:{why}"
                    followed.add(relative)
                    pending.append(relative)
        if not selected and not unreferenced_ok:
            return {}, f"impact_map_unmapped:{path}"
    return {test: tuple(sorted(reasons)) for test, reasons in sorted(picked.items())}, ""


def _test_tree_sources(root: Path, workers: int) -> tuple[dict[str, str], str]:
    """Every file under tests/ and every conftest.py above it, by repository-relative path,
    in path order.

    pytest loads a conftest.py from the repository root down to tests/ for every test, and
    a file that is not Python may be data a test reads or a script it runs, so the scan
    reads each of them too (referencing_tests). Never into __pycache__ and never through a
    link: pytest collects through one, so a linked tests/, a link under it or a linked
    conftest.py above it is a tree the scan cannot decide on. A repository without tests/
    has none. The reads are I/O bound, so they run on ``workers`` threads, and pool.map
    keeps path order, so the result equals a sequential read. ``({}, why)`` when the tree
    holds a link, cannot be listed, holds more than its bound, or a file cannot be read
    whole within its bound.
    """

    top = root / FULL_SUITE_TARGET
    found: list[tuple[str, Path]] = []
    total = 0
    try:
        if _is_link(top):
            return {}, f"tests_linked:{FULL_SUITE_TARGET}"
        if not top.is_dir():
            return {}, ""
        parts = FULL_SUITE_TARGET.split("/")
        for depth in range(len(parts)):
            above = "/".join([*parts[:depth], CONFTEST])
            if _is_link(root / above):
                return {}, f"tests_linked:{above}"
            if (root / above).is_file():
                total += (root / above).stat().st_size
                found.append((above, root / above))
        pending = [(top, FULL_SUITE_TARGET)]
        while pending:
            directory, relative = pending.pop()
            with os.scandir(directory) as entries:
                for entry in entries:
                    child = f"{relative}/{entry.name}"
                    if _is_link(entry):
                        return {}, f"tests_linked:{child}"
                    if entry.is_dir(follow_symlinks=False):
                        if entry.name != "__pycache__":
                            pending.append((Path(entry.path), child))
                    elif entry.is_file(follow_symlinks=False):
                        total += entry.stat(follow_symlinks=False).st_size
                        found.append((child, Path(entry.path)))
    except OSError as exc:
        return {}, f"tests_unlistable:{type(exc).__name__}"
    if total > REFERENCE_SCAN_MAX_TOTAL_BYTES:
        return {}, f"tests_over_{REFERENCE_SCAN_MAX_TOTAL_BYTES}_bytes"

    def read(item: tuple[str, Path]) -> tuple[str | None, str]:
        relative, path = item
        try:
            with path.open("rb") as handle:
                data = handle.read(REFERENCE_SCAN_MAX_FILE_BYTES + 1)
        except OSError as exc:
            return None, f"unreadable:{relative}:{type(exc).__name__}"
        if len(data) > REFERENCE_SCAN_MAX_FILE_BYTES:
            return None, f"over_{REFERENCE_SCAN_MAX_FILE_BYTES}_bytes:{relative}"
        return data.decode("utf-8", "replace"), ""

    found.sort()
    with ThreadPoolExecutor(max_workers=max(1, min(workers, len(found) or 1))) as pool:
        texts = list(pool.map(read, found))
    sources: dict[str, str] = {}
    for (relative, _path), (text, why) in zip(found, texts):
        if text is None:
            return {}, why
        sources[relative] = text
    return sources, ""


def _reference_needle(path: str) -> str:
    """The word that names ``path``: its file name, which every path literal ends in, or a
    Python module's stem, which an import, a module spec and ``-m`` name too and the file
    name holds; a package's ``__init__``/``__main__`` is named by its directory."""

    parts = path.split("/")
    name = parts[-1]
    if not name.endswith(".py"):
        return name
    stem = name[: -len(".py")]
    return parts[-2] if stem in ("__init__", "__main__") and len(parts) > 1 else stem


def _resume_digest(inputs: Mapping[str, Any]) -> str:
    """The key of one resume record entry: the sha256 of its inputs as canonical JSON."""

    text = json.dumps(inputs, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _is_commit_id(value: object) -> bool:
    """A full SHA-1 or SHA-256 object id, the one form a resume record's commit takes."""

    return isinstance(value, str) and COMMIT_ID.fullmatch(value) is not None


def _progress_name(step: str) -> str:
    """The file name of ``step``'s progress record in the scratch directory (NF-2026-01131)."""

    return f"{step}{NODE_PROGRESS_SUFFIX}"


def _progress_args(record: Path | PurePosixPath) -> tuple[str, ...]:
    """The pytest arguments that load NODE_PROGRESS_PLUGIN and name its ``record``."""

    return ("-p", NODE_PROGRESS_PLUGIN, f"{NODE_PROGRESS_OPTION}={record}")


def _unselected(nodes: Sequence[str], targets: Sequence[str]) -> list[str]:
    """Each of ``nodes`` that none of a suite run's ``targets`` selects, in their order.

    A path target selects every node in its file or under its directory; a node id target
    selects itself, each parametrization of it (``ID[...]``) and each node nested in it
    (``ID::...``). Each node is looked up by its own prefixes, so the work grows with the
    nodes, ~29.6k in a whole-suite record (NF-2026-01131), not with nodes times targets.
    """

    ids = {target for target in targets if "::" in target}
    paths = {target.rstrip("/") for target in targets if "::" not in target}

    def selected(node: str) -> bool:
        parts = node.partition("::")[0].split("/")
        if any("/".join(parts[:count]) in paths for count in range(1, len(parts) + 1)):
            return True
        cuts = (cut.start() for cut in NODE_ID_CUTS.finditer(node))
        return node in ids or any(node[:cut] in ids for cut in cuts)

    return [node for node in nodes if not selected(node)]


def dirty_paths(porcelain: str) -> list[str]:
    """Every path ``git status --porcelain=v1 -z`` names; a rename or copy names both."""

    paths: list[str] = []
    fields = porcelain.split("\0")
    index = 0
    while index < len(fields):
        entry = fields[index]
        index += 1
        if not entry:
            continue
        if len(entry) < 4 or entry[2] != " ":
            raise ValueError(f"unparseable git status entry {entry!r}")
        paths.append(entry[3:])
        if "R" in entry[:2] or "C" in entry[:2]:
            if index < len(fields) and fields[index]:
                paths.append(fields[index])
            index += 1
    return paths


def _repo_relative(raw: str) -> str:
    text = raw.strip().replace("\\", "/")
    path = PurePosixPath(text)
    if (
        not text
        or path.is_absolute()
        or ".." in path.parts
        or (bool(path.parts) and ":" in path.parts[0])
        or path.as_posix() == "."
    ):
        raise StepFailed(f"--allow-dirty {raw!r} is not a path inside the repository")
    return path.as_posix()


def _covered(path: str, prefixes: Sequence[str]) -> bool:
    return any(path == prefix or path.startswith(f"{prefix}/") for prefix in prefixes)


def allowed_dirty_prefixes(raw: Sequence[str]) -> tuple[str, ...]:
    """The --allow-dirty prefixes, repo-relative; refused outside the repo or over packaged input.

    The package step builds the VSIX from the working tree, so a dirty file it
    reads would ship in the VSIX while the release commit, the tag and the WSL
    suite all lack it. No prefix may equal, lie inside or contain a packaged
    root; the comparison ignores case, as Windows and macOS file systems do.
    """

    prefixes: list[str] = []
    for item in raw:
        prefix = _repo_relative(item)
        folded = prefix.casefold()
        for packaged in PACKAGED_ROOTS:
            if _covered(folded, [packaged]) or _covered(packaged, [folded]):
                raise StepFailed(
                    f"--allow-dirty {item!r} overlaps {packaged}/, which the package step "
                    "builds into the VSIX; a dirty packaged file would ship without being in "
                    "the release commit, so commit it or leave it out"
                )
        prefixes.append(prefix)
    return tuple(prefixes)


def _one_line(text: str, limit: int = MAX_LINE_CHARS) -> str:
    flat = " ".join(text.splitlines()).strip()
    return flat if len(flat) <= limit else f"{flat[: limit - 3]}..."


def _last_line(text: str) -> str:
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    return _one_line(lines[-1], 300) if lines else "no output"


# The live key shapes GitHub push protection refuses on form alone (measured 2026-12-25:
# a made-up Stripe key blocked a push). Its ghp_ and AKIA shapes are left out: GitHub checks
# their checksum or their pair, so a made-up one does not block. One table, two forms: the
# POSIX ERE ``git log -G`` takes and the compiled pattern that names the kind of a hit.
KEY_SHAPES: tuple[tuple[str, str], ...] = (
    ("stripe", r"[sr]k_live_[0-9A-Za-z]{24,}"),
    ("slack", r"xox[baprs]-[0-9]{10,}-[0-9A-Za-z-]{20,}"),
    ("google", r"AIza[0-9A-Za-z_-]{35}"),
    ("anthropic", r"sk-ant-(api|admin)[0-9]{2}-[0-9A-Za-z_-]{80,}"),
)
KEY_SHAPE_ERE = "|".join(shape for _, shape in KEY_SHAPES)
KEY_SHAPE_PATTERN = re.compile("|".join(f"(?P<{kind}>{shape})" for kind, shape in KEY_SHAPES))
# Starts a commit's lines in the scan's log; a diff line starts with +, - or a space.
KEY_SHAPE_COMMIT_MARKER = "key-shape-commit:"
MAX_KEY_SHAPE_HITS = 20
KEY_SHAPE_ADVICE = (
    "Build the test value from parts, or, when only old commits carry it, allow it on "
    "GitHub first and rerun with --key-shapes-allowed."
)


def _diff_path(text: str) -> str:
    """The path of one ``+++`` header: the new side without its ``b/``; "" for a deletion."""

    path = text.strip().strip('"')
    if path == "/dev/null":
        return ""
    return path[2:] if path.startswith("b/") else path


def _key_shape_hits(log: str) -> list[tuple[str, str, str]]:
    """Each (kind, commit, path) whose added lines match KEY_SHAPE_PATTERN, once, in order.

    ``log`` is ``git log -p -U0`` with KEY_SHAPE_COMMIT_MARKER before each commit id.
    Every commit is read on its own, so a string a later commit removes again still
    counts. Nothing but the kind, the first 8 characters of the commit and the path is
    kept: the matched text never leaves this function.
    """

    hits: list[tuple[str, str, str]] = []
    seen: set[tuple[str, str, str]] = set()
    commit = path = ""
    in_header = False
    for line in log.splitlines():
        if line.startswith(KEY_SHAPE_COMMIT_MARKER):
            commit = line[len(KEY_SHAPE_COMMIT_MARKER) :].strip()[:8]
            path, in_header = "", False
        elif line.startswith("diff --git "):
            path, in_header = "", True
        elif in_header:
            # Until the first hunk, ``+++`` is a header; inside a hunk it is added text.
            if line.startswith("+++ "):
                path = _diff_path(line[4:])
            elif line.startswith("@@"):
                in_header = False
        elif line.startswith("+"):
            for found in KEY_SHAPE_PATTERN.finditer(line, 1):
                hit = (str(found.lastgroup), commit, path)
                if hit not in seen:
                    seen.add(hit)
                    hits.append(hit)
    return hits


def _key_shape_failure(hits: Sequence[tuple[str, str, str]]) -> str:
    shown = [
        f"key_shaped_string:{kind}:{commit}:{path}"
        for kind, commit, path in hits[:MAX_KEY_SHAPE_HITS]
    ]
    more = len(hits) - len(shown)
    return "; ".join(shown) + (f" (+{more} more)" if more > 0 else "") + f". {KEY_SHAPE_ADVICE}"


# The lines of a refused push that say why: a GHnnn rule code, a rule name between dashes
# (hyphens or em dashes), a ``path:`` and a link.
PUSH_REFUSAL_LINE = re.compile(
    r"GH\d{3}|^[\u2014\u2013-]{2,}\s*\S.*?\s*[\u2014\u2013-]{2,}$|\bpath:|https://"
)
MAX_PUSH_REFUSAL_LINES = 12
MAX_PUSH_REFUSAL_LINE_CHARS = 300


def _push_refusal_lines(output: str) -> list[str]:
    """The ``remote:`` lines of a refused push worth reading, stripped, once, in order."""

    kept: list[str] = []
    for raw in output.splitlines():
        text = raw.strip()
        if not text.startswith("remote:"):
            continue
        text = text[len("remote:") :].strip().removeprefix("- ").strip()
        if text and text not in kept and PUSH_REFUSAL_LINE.search(text):
            kept.append(_one_line(text, MAX_PUSH_REFUSAL_LINE_CHARS))
            if len(kept) == MAX_PUSH_REFUSAL_LINES:
                break
    return kept


def _listing(items: Sequence[str]) -> str:
    shown = ", ".join(items[:MAX_LISTED])
    more = len(items) - MAX_LISTED
    return f"{shown} (+{more} more)" if more > 0 else shown


def _why(exc: BaseException) -> str:
    """``exc`` as one short cause: its type and strerror, else its text; never its path."""

    detail = getattr(exc, "strerror", None) or str(exc)
    return f"{type(exc).__name__}: {detail}" if detail else type(exc).__name__


def _is_link(item: Path | os.DirEntry[str]) -> bool:
    """``item`` is a symlink, or a junction where this Python tells one apart: Path and
    os.DirEntry have is_junction from Python 3.12 only, so an older one sees none."""

    return item.is_symlink() or bool(getattr(item, "is_junction", lambda: False)())


def _is_real_directory(path: Path) -> bool:
    """``path`` is a directory itself, not a symlink or a junction to one."""

    return path.is_dir() and not _is_link(path)


def _clear_read_only(name: str, top: str) -> None:
    """Make ``name`` removable: clear its read-only bit (Windows) and its directory's (POSIX).

    Never through a link, so never outside the tree under ``top``: rmtree descends only
    into real directories, so ``name``'s directory is one; ``name`` itself is left alone
    when it is a link, and the directory above ``top`` is one the prune keeps.
    """

    writable = [] if name == top else [os.path.dirname(name)]
    with contextlib.suppress(OSError):
        if not stat.S_ISLNK(os.lstat(name).st_mode) and not os.path.isjunction(name):
            writable.append(name)
    for path in writable:
        with contextlib.suppress(OSError):
            os.chmod(path, stat.S_IRWXU)


def _remove_tree(path: Path, rmtree: Callable[..., Any]) -> str | None:
    """``rmtree`` of ``path`` recording, not raising, what it refuses: None once ``path`` is gone.

    An entry refused with PermissionError, as Windows refuses a read-only file (git makes
    its objects so), is removed once more with its read-only bits cleared; an entry still
    refused is counted, and the first one named. Else the answer says why ``path`` stays.
    """

    top = os.fspath(path)
    failures = 0
    first = ""

    def retry(function: Callable[..., Any], name: str, exc: BaseException) -> None:
        nonlocal failures, first
        if isinstance(exc, PermissionError) and function in (os.unlink, os.rmdir):
            _clear_read_only(name, top)
            try:
                function(name)
                return
            except OSError as again:
                exc = again
        if isinstance(exc, FileNotFoundError):
            return  # gone already, which is all its removal wanted
        failures += 1
        if not first:
            where = "" if name == top else f"{Path(os.path.relpath(name, top)).as_posix()}: "
            first = f"{where}{_why(exc)}"

    rmtree(top, onexc=retry)
    if not os.path.lexists(top):
        return None
    if not failures:
        return "still present after rmtree"
    return f"{failures} entr{'y' if failures == 1 else 'ies'} not removed (first: {first})"


class BasetempPrune:
    """Removes the host basetemps of earlier cuts on a daemon thread, once a cut's host suite passed.

    NF-2026-02429: each cut leaves its host suite's basetemps (HOST_BASETEMP_DIRS) in its
    scratch directory, ~5 GB a release, and deleting the whole run's measured 203 s, so
    the cut that wrote them never deletes them. Each directory under .scratch/release
    (RELEASE_SCRATCH_PARTS) is one version's; of every one but ``keep_version``'s, the
    version being cut, those real directories go: every log, baseline and archive beside
    them stays, and nothing behind a link is touched.

    NF-2026-03135: pytest deletes a ``--basetemp`` that exists serially at its start, which
    measured about 17 minutes without output, so each start of a suite must find none.
    ``move_aside`` renames ``keep_version``'s own b and br to BASETEMP_ASIDE_PREFIX names in
    the same directory; ReleaseCut calls it before every host suite start (``_host_suite``,
    the serial rerun included). A rename that fails is recorded and the directory stays, as
    before. A removal that fails is recorded with its cause and never raised, so a prune
    cannot change a cut's result. ``run`` moves aside and prunes in the calling thread;
    ``start`` runs the prune on a daemon thread, which the cut starts only once its host suite
    passed (NF-2026-03413), so a cut that fails before then deletes nothing; ``join`` returns
    the summary once it ended or its timeout passed, whose state is RUNNING for a prune that
    has not ended.
    """

    NOT_RUN = "not_run"
    RUNNING = "running"
    DONE = "done"

    def __init__(
        self,
        root: Path,
        keep_version: str,
        *,
        rmtree: Callable[..., Any] = shutil.rmtree,
        rename: Callable[[Path, Path], Any] = os.rename,
    ) -> None:
        self.root = root
        self.keep_version = keep_version
        self.thread: threading.Thread | None = None
        self._rmtree = rmtree
        self._rename = rename
        self._lock = threading.Lock()
        self._state = self.NOT_RUN
        self._removed: list[str] = []
        self._errors: list[str] = []

    def start(self) -> BasetempPrune:
        """Prune on a daemon thread, which the process's exit does not wait for.

        NF-2026-03413: the caller moved ``keep_version``'s basetemps aside before its suite
        (``move_aside``) and starts the thread once that suite passed, so nothing is deleted
        while a suite collects.
        """
        thread = threading.Thread(target=self._prune, name="release-basetemp-prune", daemon=True)
        try:
            thread.start()
        except RuntimeError as exc:  # no thread to be had: the cut goes on unpruned
            self._record(error=f"the prune thread did not start: {_why(exc)}")
        else:
            self.thread = thread
        return self

    def join(self, timeout: float) -> dict[str, Any]:
        """The summary once the prune ended or ``timeout`` seconds passed, whichever is first."""

        if self.thread is not None:
            self.thread.join(timeout)
        return self.summary()

    def summary(self) -> dict[str, Any]:
        """The state, the basetemps removed so far, their count and every recorded failure."""

        with self._lock:
            state, removed, errors = self._state, list(self._removed), list(self._errors)
        return {"state": state, "removed": removed, "count": len(removed), "errors": errors}

    def run(self) -> dict[str, Any]:
        """Move aside and prune in the calling thread and return the summary; it never raises."""

        self.move_aside()
        return self._prune()

    def move_aside(self) -> None:
        """Rename ``keep_version``'s existing b and br to a free BASETEMP_ASIDE_PREFIX name.

        Synchronous and cheap, so the suite's pytest finds no old basetemp to delete. Only
        real directories move, inside a real version directory: never a link. A failing
        rename (a file still open) is recorded and leaves the directory in place; it never
        raises.
        """

        keep = self.keep_version
        where = "/".join((*RELEASE_SCRATCH_PARTS, keep))
        try:
            if not keep or keep in (".", "..") or Path(keep).name != keep:
                self._record(error=f"{where}: not a version directory name")
                return
            release = self._release_directory()
            directory = None if release is None else release / keep
            if directory is None or not _is_real_directory(directory):
                return
            for name in HOST_BASETEMP_DIRS:
                self._move(directory, name)
        except Exception as exc:  # the cut goes on, with the directories where they were
            self._record(error=f"{where}: {_why(exc)}")

    def _move(self, directory: Path, name: str) -> None:
        source = directory / name
        relative = source.relative_to(self.root).as_posix()
        try:
            if not _is_real_directory(source):
                return
            for number in range(1, MAX_BASETEMP_ASIDE + 1):
                destination = directory / f"{BASETEMP_ASIDE_PREFIX}{number}"
                if not os.path.lexists(destination):
                    break
            else:
                self._record(error=f"{relative}: not moved aside: no free name below the limit")
                return
            self._rename(source, destination)
        except Exception as exc:  # a failing rename is recorded; the directory stays
            self._record(error=f"{relative}: not moved aside: {_why(exc)}")

    def _prune(self) -> dict[str, Any]:
        with self._lock:
            self._state = self.RUNNING
        try:
            for target in self._targets():
                self._remove(target)
        except Exception as exc:  # the listing failed: what it did not reach stays
            self._record(error=f"{'/'.join(RELEASE_SCRATCH_PARTS)}: {_why(exc)}")
        finally:
            with self._lock:
                self._state = self.DONE
        return self.summary()

    def _release_directory(self) -> Path | None:
        """.scratch/release when it and .scratch are real directories, else None."""

        scratch = self.root / RELEASE_SCRATCH_PARTS[0]
        release = scratch.joinpath(*RELEASE_SCRATCH_PARTS[1:])
        # Both real: a link at either would lead the prune out of the repository.
        if not (_is_real_directory(scratch) and _is_real_directory(release)):
            return None
        return release

    def _targets(self) -> list[Path]:
        """HOST_BASETEMP_DIRS of every version directory but ``keep_version``'s, and every
        version's renamed leftovers (BASETEMP_ASIDE_PREFIX), by name."""

        release = self._release_directory()
        if release is None:
            return []
        with os.scandir(release) as entries:
            versions = sorted(
                entry.name
                for entry in entries
                if entry.is_dir(follow_symlinks=False) and not entry.is_junction()
            )
        targets: list[Path] = []
        for version in versions:
            directory = release / version
            names = [] if version == self.keep_version else list(HOST_BASETEMP_DIRS)
            targets.extend(directory / name for name in (*names, *self._leftovers(directory)))
        return targets

    def _leftovers(self, directory: Path) -> list[str]:
        """The real directories in ``directory`` named BASETEMP_ASIDE_PREFIX and a number."""

        try:
            with os.scandir(directory) as entries:
                found = [
                    entry.name
                    for entry in entries
                    if entry.name.startswith(BASETEMP_ASIDE_PREFIX)
                    and entry.name[len(BASETEMP_ASIDE_PREFIX) :].isdecimal()
                    and entry.is_dir(follow_symlinks=False)
                    and not entry.is_junction()
                ]
        except OSError as exc:  # this version's leftovers stay; the others go on
            relative = directory.relative_to(self.root).as_posix()
            self._record(error=f"{relative}: {_why(exc)}")
            return []
        return sorted(found, key=lambda name: (len(name), name))

    def _remove(self, target: Path) -> None:
        relative = target.relative_to(self.root).as_posix()
        try:
            if not _is_real_directory(target):
                return
            why = _remove_tree(target, self._rmtree)
        except Exception as exc:  # a failing removal is recorded; it never fails the cut
            why = _why(exc)
        if why is None:
            self._record(removed=relative)
        else:
            self._record(error=f"{relative}: {why}")

    def _record(self, *, removed: str | None = None, error: str | None = None) -> None:
        with self._lock:
            if removed is not None:
                self._removed.append(removed)
            if error is not None:
                self._errors.append(_one_line(error))


class ReleaseCut:
    """One ordered release cut; ``run`` returns the process exit code."""

    def __init__(self, options: Options, host: Host) -> None:
        self.options = options
        self.host = host
        self.root = host.root
        self.version = options.version
        self.tag = f"v{options.version}"
        self.vsix = f"{EXTENSION_DIR}/dist/aiworkhub-{options.version}.vsix"
        self.workers = host_test_workers(host.cpu_count)
        self.current: str | None = None
        self.baseline: frozenset[str] = frozenset()
        # The HEAD the host_tests step started on (NF-2026-03054); None until it starts. One
        # run's value: the instance holds it, no resume record or ledger does.
        self.tested_head: str | None = None
        # How the recovery line names the release commit once the commit step made it or found
        # it at HEAD (NF-2026-03197), or a continued rerun read it from its record.
        self.release_commit: str | None = None
        # NF-2026-03219: the commit the push step pushed, or the one a continued rerun names
        # (_continuation); None until then.
        self.pushed_sha: str | None = None
        # NF-2026-03197: the tail steps done for this release commit, by this run or by the cut
        # a rerun continues (_continuation), and the record that holds them; whether this run
        # holds that record on disk; the built line of VERSION for another commit the tag_free
        # step found (an unpublished build the receipt supersedes); and whether ci-watch found
        # the CI red.
        self.tail_done: set[str] = set()
        self.continuation: dict[str, Any] | None = None
        self.continuation_stored = False
        self.unpublished_build: dict[str, Any] | None = None
        self.ci_red = False
        # The sentence a red CI gets when a rerun of its cancelled jobs alone fixes it ('' if none).
        self.ci_rerun_advice = ""
        self.results: list[StepResult] = []
        # The snapshot reply of the store_snapshot step (aiworkhub.shared_store_guard), which
        # the store_check step compares the shared stores with; None until then.
        self.store_snapshot: dict[str, Any] | None = None
        # What the host and the WSL suite run, and the lane that decided it; the host_tests
        # step decides once (_decide_test_lane), and until then each is everything. The two
        # differ only when one suite resumes from the resume record (NF-2026-00976).
        self.test_targets: tuple[str, ...] = (FULL_SUITE_TARGET,)
        self.wsl_test_targets: tuple[str, ...] = (FULL_SUITE_TARGET,)
        self.test_selection: dict[str, object] = {
            "lane": None,
            "base_tag": None,
            "selected_count": None,
            "fallback_reason": "host_tests_not_run",
        }
        # The release tag the lane started from; each suite resumed from the resume record,
        # with the record's commit and failed node ids; and what each suite run proved, its
        # commit (a resumed run's) and failed node ids, which a failed cut records.
        self.base_tag: str | None = None
        self.resumed: dict[str, tuple[str, tuple[str, ...]]] = {}
        self.verdicts: dict[str, tuple[str | None, tuple[str, ...]]] = {}
        # The lane and targets a suite runs unless it resumes, and the reason string's notes
        # by origin (_note_test_selection); each suite whose entry proved stale
        # (_drop_resume_entry); and the --allow-dirty paths the worktree step found dirty.
        self.normal_lane = LANE_FULL_SUITE
        self.normal_test_targets: tuple[str, ...] = (FULL_SUITE_TARGET,)
        self.lane_notes: dict[str, str] = {}
        self.dropped: set[str] = set()
        self.dirty_allowed: tuple[str, ...] = ()
        # NF-2026-01131: the node ids each suite carries as passed from its progress record
        # (_carry); the scratch directory as WSL names it once _wsl_scratch translated it;
        # and HEAD's commit id once this cut asked for it (_head_once).
        self.carried: dict[str, tuple[str, ...]] = {}
        # NF-2026-03403: the nodes a crashed worker ended, which the continued host run leaves
        # out by exact id and the serial rerun runs instead (_continue_after_crash).
        self.left_out: dict[str, tuple[str, ...]] = {}
        self.wsl_scratch: PurePosixPath | None = None
        self._head: str | None = None
        self._head_asked = False
        # NF-2026-03138: the dirty --allow-dirty paths HEAD does not hold (_untracked_once),
        # and their bytes' digests, None inside when one cannot be read (_untracked_digests).
        self._untracked: frozenset[str] | None = None
        self._digests: tuple[dict[str, str] | None] | None = None
        # NF-2026-02429: earlier versions' host basetemps, removed on a daemon thread the
        # cut starts once its host suite passed (_run_steps) and joins before it reports.
        self.basetemp_prune = BasetempPrune(self.root, self.version, rmtree=host.rmtree)
        self._prune_started = False  # NF-2026-03413: set when the thread starts (_run_steps)
        self.pruned_basetemps: dict[str, Any] = self.basetemp_prune.summary()
        self._steps: dict[str, Callable[[], str]] = {
            "version": self._step_version,
            "changelog": self._step_changelog,
            "readme": self._step_readme,
            "worktree": self._step_worktree,
            "branch": self._step_branch,
            "tag_free": self._step_tag_free,
            "gh": self._step_gh,
            "wsl": self._step_wsl,
            "first_contact": self._step_first_contact,
            "store_snapshot": self._step_store_snapshot,
            "private_names": self._step_private_names,
            "bump": self._step_bump,
            "metadata_check": self._step_metadata_check,
            "host_tests": self._step_host_tests,
            "package": self._step_package,
            "commit": self._step_commit,
            "wsl_tests": self._step_wsl_tests,
            "first_contact_replay": self._step_first_contact_replay,
            "receipt": self._step_receipt,
            "store_check": self._step_store_check,
            "push": self._step_push,
            CI_WATCH_STEP: self._step_ci_watch,
            TAG_STEP: self._step_tag,
            PUSH_TAG_STEP: self._step_push_tag,
            RELEASE_WATCH_STEP: self._step_release_watch,
        }

    @property
    def scratch(self) -> Path:
        """.scratch/release/VERSION, used only once the version step accepted VERSION."""

        return self.root.joinpath(*RELEASE_SCRATCH_PARTS, self.version)

    @property
    def wsl_basetemp(self) -> PurePosixPath:
        return PurePosixPath(f"{WSL_BASETEMP_PREFIX}{self.version}")

    @property
    def wsl_tree(self) -> PurePosixPath:
        """Where WSL extracts HEAD and runs its suite: beside wsl_basetemp, never inside it.

        On the Linux filesystem, as a suite run in a tree on the 9p-mounted /mnt/ scratch
        sat in IO wait (NF-2026-02315: 18.8% iowait, 75% idle, workers in D state). A
        sibling, because pytest removes an existing --basetemp before it uses it.
        """

        return PurePosixPath(f"{WSL_BASETEMP_PREFIX}{self.version}-tree")

    @property
    def wsl_shim_dir(self) -> PurePosixPath:
        """Where a WSL suite run writes its failing CLI shims (_wsl_shimmed): a sibling of
        wsl_basetemp, which pytest clears, and of wsl_tree, whose checkout the suite's git
        tests inspect."""

        return PurePosixPath(f"{WSL_BASETEMP_PREFIX}{self.version}-shims")

    # -- the run -----------------------------------------------------------

    def run(self) -> int:
        # NF-2026-03193: a cut stopped after its bump undoes that bump before any step.
        self._undo_stopped_bump()
        failed = self._refused_allow_dirty()
        if failed is None:
            failed = self._refused_unseen_tag()
        if failed is None:
            failed = self._run_steps()
        else:
            # Refused before any step ran: the worktree step owns the --allow-dirty rule, the
            # gh step the rule that --push tags only a commit whose CI was read.
            not_run = f"{failed.name} failed"
            self.results = [
                failed if name == failed.name else StepResult(name, "not_run", not_run)
                for name in STEPS
            ]
        # Before the recovery line, which stays the one just above the summary.
        self.pruned_basetemps = self._join_basetemp_prune()
        recovery = self._recovery(failed)
        # A cut that failed before store_check still checks the stores it snapshotted.
        stores = self._stores_after_failed_cut(failed)
        if stores is not None:
            recovery = stores if recovery is None else f"{recovery}; {stores}"
        if recovery is not None and self.verdicts:
            # NF-2026-00976: what the suites proved, which a rerun of this version resumes from.
            noted = self._write_resume_record()
            if noted:
                recovery = f"{recovery}; {noted}"
        if recovery is not None:
            self.host.out(f"recovery: {recovery}")
        self.host.out(json.dumps(self._summary(failed, recovery), sort_keys=True))
        return 0 if failed is None else 1

    def _undo_stopped_bump(self) -> None:
        """Undo the bump a stopped cut left, when HEAD is still the commit that cut started on.

        NF-2026-03193: the bump step recorded HEAD and the sha256 of each file it wrote
        (_record_bump). Each recorded generated file (_generated_files) whose bytes still have
        its digest is restored from HEAD, and only then: the record is readable, HEAD is the
        recorded commit and HEAD's canonical version file does not carry VERSION. A file edited
        since the bump keeps its bytes, and the worktree step's refusal names it. The release
        documents the bump projected are recorded but not restored: the rerun rewrites them, and
        HEAD's copies lack the VERSION prose its preflight needs. CHANGELOG.md is never written by
        the bump and never restored. The record goes once the run has acted on it. A dry run names
        what it would restore and writes nothing. No git command runs without a record.
        """

        path = self.scratch / BUMP_RECORD_NAME
        if not path.is_file():
            return
        record, why = _read_bump_record(path, self.version)
        if record is None:
            self._emit("kept", "bump", f"{self._relative(path)} unusable ({why}); nothing restored")
            return
        recorded = str(record["head"])
        try:
            head = self._read_head()
        except StepFailed as exc:
            self._emit("kept", "bump", f"HEAD cannot be read ({exc}); nothing restored")
            return
        if head != recorded:
            self._emit(
                "kept",
                "bump",
                f"HEAD is {head[:12]}, not the recorded {recorded[:12]}; nothing restored",
            )
            return
        shown = self._git("show", f"HEAD:{release_metadata.CANONICAL_VERSION_FILE}")
        if shown.returncode != 0:
            self._emit("kept", "bump", "HEAD's version file cannot be read; nothing restored")
            return
        version_line = f'__version__ = "{self.version}"'
        if version_line in shown.stdout or version_line.replace('"', "'") in shown.stdout:
            self._emit("kept", "bump", f"HEAD already carries {self.version}; nothing restored")
            return
        generated = set(self._generated_files())
        restore: list[str] = []
        changed: list[str] = []
        for rel in sorted(record["files"]):
            if rel not in generated:
                continue
            if _file_digest(self.root / rel) == record["files"][rel]:
                restore.append(rel)
            else:
                changed.append(rel)
        documents = sorted(rel for rel in record["files"] if rel not in generated)
        if restore and not self.options.dry_run:
            try:
                self._require(self._git("checkout", "HEAD", "--", *restore), "git checkout HEAD")
            except StepFailed as exc:
                self._emit("failed", "bump", f"{exc}; the record stays for a rerun")
                return
        if not self.options.dry_run:
            path.unlink(missing_ok=True)
        parts: list[str] = []
        if restore:
            verb = "would restore" if self.options.dry_run else "restored from HEAD"
            parts.append(f"{verb} {_listing(restore)}")
        if changed:
            parts.append(f"left alone, changed since the bump: {_listing(changed)}")
        if documents:
            parts.append(
                f"release documents the rerun rewrites, left as they are: {_listing(documents)}"
            )
        if parts:
            self._emit("restored", "bump", "; ".join(parts))

    def _refused_allow_dirty(self) -> StepResult | None:
        """The worktree step's refusal of an --allow-dirty prefix, made before any step runs."""

        try:
            allowed_dirty_prefixes(self.options.allow_dirty)
        except StepFailed as refusal:
            result = StepResult("worktree", "failed", _one_line(str(refusal)))
            self._emit("FAILED", result.name, result.detail)
            return result
        return None

    def _refused_unseen_tag(self) -> StepResult | None:
        """NF-2026-03197: --push with --ci-watch-minutes 0 is refused before any step runs.

        With --push the tag is made only once ci-watch saw the CI of the release commit
        green, and a bound of 0 minutes reads it never: the cut would tag a commit whose CI
        nobody saw. Named as the gh step's failure, the preflight of the CI reader.
        """

        if not self.options.push or self.options.ci_watch_minutes > 0:
            return None
        result = StepResult(
            "gh",
            "failed",
            f"--push with --ci-watch-minutes 0 would tag {self.tag} on a commit whose CI nobody "
            f"saw; give --ci-watch-minutes a bound above 0 (default "
            f"{CI_WATCH_DEFAULT_MINUTES:g}), or cut without --push and publish by hand",
        )
        self._emit("FAILED", result.name, result.detail)
        return result

    def _run_steps(self) -> StepResult | None:
        """Every step in order up to the first failure, which it returns.

        NF-2026-03197: a rerun of the same command continues at the tail step its record
        names (_continuation), every step before it done for that release commit. The record
        is written before the first tail step and updated after each one; a finished cut
        drops it.
        """

        dry_run = self.options.dry_run
        failed: StepResult | None = None
        continue_at = self._continuation()
        for name in STEPS:
            if failed is not None:
                self.results.append(StepResult(name, "not_run", f"{failed.name} failed"))
            elif continue_at is not None and STEPS.index(name) < STEPS.index(continue_at):
                done = StepResult(
                    name,
                    "skipped",
                    f"done by the cut of {str(self.release_commit)[:12]}; "
                    f"continuing at {continue_at}",
                )
                self.results.append(done)
                self._emit(done.status, name, done.detail)
            elif dry_run and name in CUT_STEPS + WATCH_STEPS:
                self.results.append(StepResult(name, "planned", self._plan(name)))
            else:
                host_suite_passed = STEPS.index(name) > STEPS.index("host_tests")
                if host_suite_passed and not self._prune_started:
                    # NF-2026-03413: the prune starts once the host suite has passed (or a cut that
                    # carried it did not run it), before the first step after it. A cut that fails
                    # before then deletes nothing, and its renamed basetemps wait for the next cut.
                    self._prune_started = True
                    self.basetemp_prune.start()
                if name == TAIL_STEPS[0] and continue_at is None:
                    self._start_continuation()
                if name in CUT_STEPS + WATCH_STEPS:
                    self._emit("run", name, self._plan(name))
                result = self._run_step(name)
                if result.status == "failed":
                    failed = result
                elif name in TAIL_STEPS:
                    self._finish_tail_step(name)
                elif dry_run and name == "version":
                    # Every plan line is built from VERSION, the scratch path among
                    # them, so the plan waits for the version step to accept it.
                    for planned in STEPS:
                        self._emit("plan", planned, self._plan(planned))
        if failed is None and not dry_run:
            self._drop_continuation()
        return failed

    def _join_basetemp_prune(self) -> dict[str, Any]:
        """The prune's summary once it ended or BASETEMP_PRUNE_JOIN_SECONDS passed.

        A prune that removed, failed or still runs prints one line naming that, above the
        recovery line; what it did is never the cut's result, which only the steps decide.
        """

        pruned = self.basetemp_prune.join(BASETEMP_PRUNE_JOIN_SECONDS)
        removed, errors = pruned["removed"], pruned["errors"]
        running = pruned["state"] == BasetempPrune.RUNNING
        if not (removed or errors or running):
            return pruned  # nothing to name; the summary's pruned_basetemps still says so
        detail = f"{len(removed)} earlier basetemp(s) removed"
        if removed:
            detail += f": {_listing(removed)}"
        if running:
            detail += (
                f"; still running after {BASETEMP_PRUNE_JOIN_SECONDS:g} s, so the next cut "
                "removes what it leaves"
            )
        if errors:
            detail += f"; {len(errors)} not removed: {_listing(errors)}"
        self._emit("pruned", "basetemps", _one_line(detail))
        return pruned

    def _run_step(self, name: str) -> StepResult:
        try:
            status, detail = "ok", self._steps[name]()
        except StepSkipped as skipped:
            status, detail = "skipped", str(skipped)
        except StepFailed as failure:
            status, detail = "failed", str(failure)
        except (OSError, ValueError) as exc:
            status, detail = "failed", str(exc) or type(exc).__name__
        except Exception as exc:  # a step bug still ends as a named failure in the summary
            status, detail = "failed", f"{type(exc).__name__}: {exc}"
        # An ok detail is the step's own text and the cut report has to name every
        # node that passed alone, so it is not held to the bounded line.
        limit = len(detail) if status == "ok" else MAX_LINE_CHARS
        result = StepResult(name, status, _one_line(detail, limit))
        self.results.append(result)
        self._emit("FAILED" if status == "failed" else status, name, result.detail)
        return result

    def _emit(self, status: str, name: str, detail: str) -> None:
        self.host.out(f"{status:<8}{name}: {detail}")

    def _summary(self, failed: StepResult | None, recovery: str | None) -> dict[str, object]:
        return {
            "schema_id": SCHEMA_ID,
            "ok": failed is None,
            "version": self.version,
            "tag": self.tag,
            "current_version": self.current,
            "dry_run": self.options.dry_run,
            "push": self.options.push,
            "skip_wsl": self.options.skip_wsl,
            "skip_first_contact": self.options.skip_first_contact,
            "host_test_workers": self.workers,
            "test_selection": dict(self.test_selection),
            "pruned_basetemps": self.pruned_basetemps,
            "failed_step": failed.name if failed is not None else None,
            "reason": failed.detail if failed is not None else None,
            "completed_steps": [result.name for result in self.results if result.status == "ok"],
            "recovery": recovery,
            "steps": [result.to_dict() for result in self.results],
        }

    def _recovery(self, failed: StepResult | None) -> str | None:
        """One line naming what a failed cut already changed; None when it changed nothing.

        Before the release commit, what the bump rewrote is restored before a rerun. From
        the release commit on nothing is (NF-2026-03197): the rerun of the same command
        keeps HEAD as the release commit of VERSION, and from the receipt on it continues
        at the failed step (_continuation). A red CI left no tag, so VERSION stays free for
        a fix on main. Never a reset of the release commit, nor a checkout of the ledger,
        which alone holds the earlier cuts' built lines.
        """

        if failed is None or failed.name in PREFLIGHT_STEPS:
            return None
        if self.release_commit is None:
            done = {result.name for result in self.results if result.status == "ok"}
            files = " ".join(self._generated_files())
            rewrote = "rewrote" if "bump" in done else "may have rewritten"
            return (
                f"the bump {rewrote} {files}; a rerun must restore them first: "
                f"git checkout -- {files}"
            )
        changed = [f"release commit {self.release_commit} carries {self.version}"]
        if "receipt" in self.tail_done:
            changed.append(f"its built line is in {RELEASE_LEDGER}")
        if self.options.push and "push" in self.tail_done:
            changed.append(f"{MAIN_BRANCH} is pushed to {REMOTE}")
        if TAG_STEP in self.tail_done:
            changed.append(f"tag {self.tag} names it")
        if self.options.push and PUSH_TAG_STEP in self.tail_done:
            changed.append(f"{self.tag} is pushed to {REMOTE}")
        if self.ci_red:
            fix = self.ci_rerun_advice or (
                f"fix {MAIN_BRANCH} with ordinary commits, then rerun the same command"
            )
            then = f"no tag was made, so {self.version} stays free: {fix}"
        elif failed.name in TAIL_STEPS and self.continuation_stored:
            record = self._relative(self.scratch / CONTINUATION_RECORD)
            then = (
                f"nothing to restore: rerun the same command to continue at {failed.name} "
                f"({record}, while HEAD is {str(self.release_commit)[:12]})"
            )
        elif failed.name in TAIL_STEPS:
            then = (
                "nothing to restore: no continuation record holds this cut, so a rerun of the "
                "same command runs every step again"
            )
        else:
            then = (
                "nothing to restore: a rerun of the same command keeps HEAD as the release "
                f"commit of {self.version}"
            )
        return f"{'; '.join(changed)}; {then}"

    # -- commands ----------------------------------------------------------

    def _run(
        self,
        argv: Sequence[str],
        *,
        env: Mapping[str, str] | None = None,
        timeout: float | None = None,
    ) -> Completed:
        return self.host.runner(
            list(argv),
            cwd=self.root,
            env=self.host.env if env is None else env,
            timeout=timeout,
        )

    def _git(self, *args: str, timeout: float = GIT_TIMEOUT_SECONDS) -> Completed:
        return self._run(["git", *args], timeout=timeout)

    def _wsl(self, *args: str) -> Completed:
        # MSYS_NO_PATHCONV=1: a Git-for-Windows layer between here and wsl.exe
        # must not rewrite the Linux-side arguments into Windows paths.
        env = {**self.host.env, "MSYS_NO_PATHCONV": "1"}
        return self._run(["wsl", *args], env=env)

    def _wsl_in(self, directory: PurePosixPath, inner: Sequence[str]) -> Completed:
        """``inner`` run by WSL inside ``directory``; exit 97 when WSL cannot enter it."""

        return self._wsl("-e", "sh", "-c", _wsl_guarded_script(directory, inner))

    @staticmethod
    def _require(done: Completed, what: str) -> Completed:
        if done.returncode != 0:
            raise StepFailed(f"{what} failed (exit {done.returncode}): {_last_line(done.output)}")
        return done

    def _relative(self, path: Path) -> str:
        return path.relative_to(self.root).as_posix()

    def _write_log(self, name: str, done: Completed) -> str:
        self.scratch.mkdir(parents=True, exist_ok=True)
        path = self.scratch / f"{name}.log"
        path.write_text(done.output, encoding="utf-8", newline="")
        return self._relative(path)

    @staticmethod
    def _generated_files() -> tuple[str, ...]:
        return (release_metadata.CANONICAL_VERSION_FILE, *release_metadata.PROJECTION_FILES)

    def _release_files(self) -> tuple[str, ...]:
        # The release ledger is host-local (.gitignore, 77a9c5ac): it is appended, never committed.
        return (*self._generated_files(), *release_metadata.RELEASE_DOCUMENTS)

    def _host_test_argv(self, nodes: Sequence[str] = ()) -> list[str]:
        # With nodes: the serial rerun of exactly those ids, in a basetemp of its own
        # because deleting the full run's basetemp measured 203 s; a later cut's
        # BasetempPrune removes both once a cut's host suite has passed, and a rerun of this cut
        # renames them aside first, as pytest would delete them serially. Both runs pass the
        # per-test --timeout, so a stuck test fails with its stack instead of hanging,
        # PYTEST_HANG_OPTIONS, so one that pytest-timeout never ends still ends, and right
        # after -n XDIST_NO_RESTART_OPTION, so the worker that ending crashes ends the run
        # instead of xdist starting another (NF-2026-01147); under -n 0 it starts none.
        # Only the whole-suite run loads TEST_IMPACT_RECORDER_PLUGIN: the recorder would
        # refuse a narrowed run or a rerun the map anyway, so neither carries it, nor does
        # a run that skips the nodes its progress record carries as passed (NF-2026-01131).
        # Every run loads NODE_PROGRESS_PLUGIN with the record it names (_record_name): the
        # whole-suite run its progress record, any other run, each serial rerun included,
        # an in-flight record of its own. That plugin comes after -n, so the recorder stays
        # the first one named.
        whole = not nodes and self.test_targets == (FULL_SUITE_TARGET,)
        records = whole and "host_tests" not in self.carried
        return [
            self.host.python,
            "-m",
            "pytest",
            "-q",
            "-rfE",
            f"--timeout={PYTEST_TIMEOUT_SECONDS}",
            *PYTEST_HANG_OPTIONS,
            *(("-p", TEST_IMPACT_RECORDER_PLUGIN) if records else ()),
            "-n",
            "0" if nodes else _xdist_flag(self.workers),
            XDIST_NO_RESTART_OPTION,
            *_progress_args(self.scratch / self._record_name("host_tests", nodes)),
            f"{BASETEMP_OPTION}{self.scratch / (HOST_RERUN_BASETEMP if nodes else HOST_BASETEMP)}",
            *(nodes or self.test_targets),
        ]

    def _wsl_test_command(self, nodes: Sequence[str] = ()) -> list[str]:
        # PYTHONPATH=src with the ini pythonpath cleared, the way
        # aiworkhub.recipes.posix_replay runs the suite: children the tests
        # start import the archived tree as well. The basetemp sits on the Linux
        # filesystem, which the POSIX suite needs for sockets and file modes;
        # _step_wsl_tests removes it after the run. With nodes: the serial rerun
        # of exactly those ids, in the same basetemp. Both pass the per-test
        # --timeout the host suite does, which the wsl preflight checks WSL can load,
        # its PYTEST_HANG_OPTIONS and, right after -n, its XDIST_NO_RESTART_OPTION
        # (NF-2026-01147). NF-2026-01131: every run also loads
        # NODE_PROGRESS_PLUGIN with the record it names (_record_name) under the path WSL
        # gave the scratch directory (_wsl_scratch): a whole-suite run its progress record,
        # any other run, each serial rerun included, an in-flight record of its own. That
        # path is derived here, never passed in, so the step, the plan and any later caller
        # build one and the same command.
        # NF-2026-02900: every run, resumed and rerun ones included, goes through
        # _wsl_shimmed, so no test reaches a real provider CLI through WSL interop.
        scratch = self.wsl_scratch
        progress: tuple[str, ...] = ()
        if scratch is not None:
            progress = _progress_args(scratch / self._record_name("wsl_tests", nodes))
        pytest_run = [
            "env",
            "PYTHONPATH=src",
            self.options.wsl_python,
            "-m",
            "pytest",
            "-q",
            "-rfE",
            f"--timeout={PYTEST_TIMEOUT_SECONDS}",
            *PYTEST_HANG_OPTIONS,
            "-p",
            "no:cacheprovider",
            "-o",
            "pythonpath=",
            "-n",
            "0" if nodes else _xdist_flag(self.workers),
            XDIST_NO_RESTART_OPTION,
            *progress,
            f"{BASETEMP_OPTION}{self.wsl_basetemp}",
            *(nodes or self.wsl_test_targets),
        ]
        return _wsl_shimmed(self.wsl_shim_dir, _wsl_shim_names(), pytest_run)

    @staticmethod
    def _package_argv() -> list[str]:
        return ["npm", "--prefix", EXTENSION_DIR, "run", "package"]

    def _commit_args(self) -> list[str]:
        return ["commit", "-m", f"release: {self.version}", "--", *self._release_files()]

    def _receipt_argv(self) -> list[str]:
        return [
            self.host.python,
            RECEIPT_SCRIPT,
            "record",
            "--version",
            self.version,
            "--vsix",
            self.vsix,
            "--repo-root",
            str(self.root),
        ]

    def _push_args(self) -> list[str]:
        # NF-2026-03197: main alone; the tag waits for the CI of the pushed commit.
        return ["push", REMOTE, f"refs/heads/{MAIN_BRANCH}"]

    def _push_tag_args(self) -> list[str]:
        # NF-2026-03197: the tag alone, pushed once the CI of the commit it names is green.
        return ["push", REMOTE, f"refs/tags/{self.tag}"]

    def _plan(self, name: str) -> str:
        if self.options.skip_wsl and name in ("wsl", "wsl_tests"):
            return "skipped: --skip-wsl"
        if self.options.skip_first_contact and name in ("first_contact", "first_contact_replay"):
            return "skipped: --skip-first-contact"
        if name in PUSH_ONLY_STEPS and not self.options.push:
            return "skipped: --push not given"
        scratch = self._relative(self.scratch)
        baseline = str(self.options.wsl_baseline) if self.options.wsl_baseline else "none"
        plans = {
            "version": f"{self.version} succeeds {release_metadata.CANONICAL_VERSION_FILE}"
            " (x.y.99 -> x.(y+1).0)",
            "changelog": f"CHANGELOG.md [{self.version}] and the extension CHANGELOG name it",
            "readme": f"each README has one '## What's new in {self.version}' section",
            "worktree": "git status --porcelain=v1 -z --untracked-files=all",
            "branch": f"git symbolic-ref --quiet --short HEAD is {MAIN_BRANCH}",
            "tag_free": f"git rev-parse --quiet --verify refs/tags/{self.tag} and git ls-remote "
            f"--tags {REMOTE} refs/tags/{self.tag} find nothing; a built line of {self.version} "
            f"in {RELEASE_LEDGER} for another commit is named an unpublished build, and an "
            "installed line of it fails the step",
            "gh": "gh auth status: installed and logged in, as ci-watch reads the CI of the "
            "release commit with it before the tag is made",
            "wsl": f"wsl -e {self.options.wsl_python} -c {shlex.quote(WSL_IMPORT_PROBE)}; "
            f"wslpath -a {scratch} must lie under {WSL_MOUNT_ROOT}; baseline {baseline}",
            "first_contact": f"each {'/'.join(FIRST_CONTACT_BASELINE_PARTS)}/*.json parses and "
            f"its clone in {'/'.join(FIRST_CONTACT_SOURCE_PARTS)}/CORPUS_ID exists; nothing "
            "replayed here, the replays run in first_contact_replay; skipped without baselines",
            "first_contact_replay": f"{FIRST_CONTACT_SCRIPT} --replay each "
            f"{'/'.join(FIRST_CONTACT_BASELINE_PARTS)}/*.json, one after another, against its "
            f"clone in {'/'.join(FIRST_CONTACT_SOURCE_PARTS)}/CORPUS_ID, artifacts in "
            f"{scratch}/first_contact_CORPUS_ID.json, once the host and the WSL suite passed; "
            "token-free, never --with-card; skipped without baselines",
            "bump": f"release_metadata.bump {self.version}, then release_metadata.project_notes "
            f"{self.version} --write fills the extension CHANGELOG and both READMEs from the "
            "CHANGELOG.md section",
            "metadata_check": f"release_metadata.check --tag {self.tag}",
            "host_tests": f"{shlex.join(self._host_test_argv())}; faulthandler dumps every "
            "thread and ends the worker of a test still running "
            f"{FAULTHANDLER_HEADROOM_SECONDS} s past --timeout, the same for wsl_tests; "
            f"{XDIST_NO_RESTART_OPTION} ends a run whose worker crashed, faulthandler's "
            "included, instead of xdist replacing that worker, and a run that exits 0 or 1 "
            "while its record does not hold each node the run collected as finished, one "
            "started and not finished, a crashed worker's or one never started, fails the "
            "step without a verdict, whatever the serial rerun of its failed nodes shows, the "
            "same for wsl_tests; and a "
            "run with neither new output nor a new test directory for "
            f"{STALL_BUDGET_SECONDS:g} s is ended; {FULL_SUITE_TARGET} narrows to "
            "the test-impact selection since the last v* tag, the same for wsl_tests, when the "
            "map vouches for every changed path, the tests naming a path it does not record "
            "standing in for it, and neither --full-suite nor the CHANGELOG "
            f"notes' {FULL_SUITE_MARKER} asks for everything; only a whole-suite run loads "
            f"-p {TEST_IMPACT_RECORDER_PLUGIN}, which records the map the next cut narrows with; "
            "a rerun after a failed cut resumes each suite whose entry in "
            f"{scratch}/{RESUME_RECORD} matches its inputs; a whole-suite run, the same for "
            f"wsl_tests, streams each node to {scratch}/STEP{NODE_PROGRESS_SUFFIX} "
            f"(-p {NODE_PROGRESS_PLUGIN}), and the rerun of a suite without an entry skips "
            "what a matching record holds as passed but for what changed since its commit; "
            f"every other run streams to STEP{NODE_IN_FLIGHT_SUFFIX} and each serial rerun "
            f"to STEP{NODE_RERUN_IN_FLIGHT_SUFFIX}, which only a stall reads",
            "package": shlex.join(self._package_argv()),
            "commit": shlex.join(["git", *self._commit_args()]),
            "wsl_tests": f"git archive HEAD to {scratch}/head.tar, read at its wslpath -a path "
            f"(refused unless under {WSL_MOUNT_ROOT}) and extracted into {self.wsl_tree} on the "
            "Linux filesystem, committed there by "
            f"{', then '.join(shlex.join(argv) for argv in WSL_TREE_GIT_COMMANDS)}, "
            f"each WSL command behind 'cd -- DIR || exit {WSL_CD_FAILED}'; MSYS_NO_PATHCONV=1 "
            f"{shlex.join(self._wsl_test_command())} in {self.wsl_tree}; the tree, head.tar, "
            f"{self.wsl_shim_dir} and {self.wsl_basetemp} removed before and after; "
            f"baseline {baseline}",
            "receipt": shlex.join(self._receipt_argv()),
            "store_snapshot": "aiworkhub.shared_store_guard.snapshot copies the four tracked "
            "stores (backup API) and their sentinel to .aiworkhub/runtime/store_snapshots/; "
            "--dry-run only checks them against the newest sentinel",
            "private_names": "aiworkhub.private_names.scan of every TEXT column of the "
            "git-tracked .aiworkhub/**/*.sqlite against the local deny list; skipped without one",
            "store_check": "aiworkhub.shared_store_guard.check against this cut's snapshot; a "
            "store that lost rows is restored from it (backup API, never git) and the cut "
            "fails naming the store and its counts",
            "push": shlex.join(["git", *self._push_args()]),
            CI_WATCH_STEP: "aiworkhub.recipes.ci_failures.collect for the pushed release commit "
            f"every {CI_WATCH_POLL_SECONDS:g} s for up to {self.options.ci_watch_minutes:g} min "
            "until its CI is settled; reads only, it never pushes, tags, deletes or reruns "
            "anything; red names workflow, job and step, and red, an unsettled bound or a state "
            f"that cannot be read is not green and leaves {self.tag} unmade; a rerun continues "
            f"at a failed step from the receipt on ({scratch}/{CONTINUATION_RECORD})",
            TAG_STEP: f"git tag {self.tag} on the release commit"
            + (" once ci-watch saw its CI green" if self.options.push else "")
            + "; a tag already on that commit is kept, one on another commit fails the step, "
            "and no tag is ever moved",
            PUSH_TAG_STEP: shlex.join(["git", *self._push_tag_args()]),
            RELEASE_WATCH_STEP: f"gh release view {self.tag} every {CI_WATCH_POLL_SECONDS:g} s "
            f"for up to {self.options.ci_watch_minutes:g} min until the GitHub Release exists "
            "and is not a draft; reads only",
        }
        return plans[name]

    # -- preflight ---------------------------------------------------------

    def _tag_exists(self) -> bool:
        """Whether refs/tags/vVERSION exists; any git answer but 0 and 1 stops the step."""

        done = self._git("rev-parse", "--quiet", "--verify", f"refs/tags/{self.tag}")
        if done.returncode not in (0, 1):
            self._require(done, f"git rev-parse --verify refs/tags/{self.tag}")
        return done.returncode == 0

    def _step_version(self) -> str:
        current = release_metadata.canonical_version(self.root)
        self.current = current
        # NF-2026-02783: a version equal to the working version a local VSIX build wrote is
        # accepted while no tag names it; the bump step is then a no-op.
        tag_exists = self._tag_exists() if self.version == current else False
        try:
            working = release_metadata.validate_release(
                current, self.version, tag_exists=tag_exists
            )
        except ValueError as refusal:
            raise StepFailed(str(refusal)) from refusal
        if working:
            # NF-2026-03197: HEAD may carry VERSION in every release file (a cut whose CI was
            # red left its release commit): the bump and commit steps then make none.
            return f"working version already at {self.version} (local build), no tag"
        return f"{current} -> {self.version}"

    def _dirty_release_files(self) -> list[str]:
        """The release files (projections and documents) that are dirty against HEAD.

        NF-2026-02888 refused a VERSION already committed at HEAD with every release file
        clean, as ``git commit -- <release files>`` would have nothing to add. NF-2026-03197:
        that is the state a cut whose CI was red leaves, and a fix commit on top keeps it, so
        HEAD is then the release commit and the bump and commit steps say so instead.
        """

        status = self._require(
            self._git(
                "status",
                "--porcelain=v1",
                "-z",
                "--untracked-files=no",
                "--",
                *self._release_files(),
            ),
            "git status",
        )
        return dirty_paths(status.stdout)

    def _head_carries_version(self) -> bool:
        """Whether HEAD already carries VERSION in every release file: no bump, no commit.

        The canonical file and every projection name VERSION and no release file is dirty. A
        projection at another version is never called carried: metadata_check refuses it.
        """

        if self.current != self.version:
            return False
        projected = release_metadata.projected_versions(self.root)
        if any(found != self.version for found in projected.values()):
            return False
        return not self._dirty_release_files()

    def _narrative_gaps(self, *, readmes: bool) -> str:
        """Why a release document is not ready, or "" when each is, or the projection fills it.

        NF-2026-03222: the bump step projects the CHANGELOG.md section into a document that
        does not yet name the version, so such a gap is none when ``project_notes`` succeeds
        and its refusal is the reason when it does not.
        """
        gaps = release_metadata.narrative_mismatches(self.root, self.version)
        wanted = sorted(
            relative
            for relative in gaps
            if (relative in release_metadata.SINGLE_WHATS_NEW_READMES) == readmes
        )
        if not wanted:
            return ""
        try:
            release_metadata.project_notes(self.root, self.version)
        except ValueError as refusal:
            reason = str(refusal)
            if any(reason.startswith(f"{relative}:") for relative in wanted):
                return reason
            return f"{'; '.join(wanted)}: {reason}"
        return ""

    def _step_changelog(self) -> str:
        notes = release_metadata.changelog_section(self.root, self.tag)
        gaps = self._narrative_gaps(readmes=False)
        if gaps:
            raise StepFailed(gaps)
        return (
            f"CHANGELOG.md [{self.version}] has {len(notes.splitlines())} line(s) of "
            "notes and the extension CHANGELOG names it"
        )

    def _step_readme(self) -> str:
        gaps = self._narrative_gaps(readmes=True)
        if gaps:
            raise StepFailed(gaps)
        return f"each README has exactly one '## What's new in {self.version}' section"

    def _step_worktree(self) -> str:
        allowed = allowed_dirty_prefixes(self.options.allow_dirty)
        status = self._require(
            self._git("status", "--porcelain=v1", "-z", "--untracked-files=all"), "git status"
        )
        dirty = sorted(set(dirty_paths(status.stdout)))
        generated = set(self._generated_files())
        stale = [path for path in dirty if path in generated]
        if stale:
            raise StepFailed(
                f"generated by the bump, so they must be clean before a cut: {_listing(stale)}"
            )
        documents = {*release_metadata.RELEASE_DOCUMENTS, RELEASE_LEDGER}
        stray = [path for path in dirty if path not in documents and not _covered(path, allowed)]
        if stray:
            raise StepFailed(
                f"dirty outside the release documents and --allow-dirty: {_listing(stray)}"
            )
        # NF-2026-00976: the host suite runs on these too, and no commit holds them.
        self.dirty_allowed = tuple(path for path in dirty if path not in documents)
        return f"{len(dirty)} dirty path(s), each a release document or under --allow-dirty"

    def _step_branch(self) -> str:
        done = self._git("symbolic-ref", "--quiet", "--short", "HEAD")
        if done.returncode == 1:
            raise StepFailed(f"HEAD is detached; a release is cut from {MAIN_BRANCH}")
        branch = self._require(done, "git symbolic-ref HEAD").stdout.strip()
        if branch != MAIN_BRANCH:
            raise StepFailed(f"HEAD is on {branch!r}; a release is cut from {MAIN_BRANCH}")
        return f"HEAD is {MAIN_BRANCH}"

    def _step_tag_free(self) -> str:
        """Tag vVERSION exists neither here nor on origin; then the ledger's word on VERSION.

        NF-2026-03197: a red CI leaves no tag, so VERSION is cut again after a fix, and a tag
        that only origin holds (pushed from another clone) is as taken as a local one.
        """

        if self._tag_exists():
            raise StepFailed(f"tag {self.tag} already exists")
        remote = self._remote_tag()
        if remote is not None:
            raise StepFailed(f"tag {self.tag} already exists on {REMOTE} ({remote[:12]})")
        return f"tag {self.tag} is free here and on {REMOTE}{self._unpublished_build_note()}"

    def _remote_tag(self) -> str | None:
        """The object id tag vVERSION has on origin, or None when origin has no such tag.

        ``git ls-remote --tags origin refs/tags/vVERSION`` answers one ``ID<TAB>REF`` line per
        ref, the peeled ``^{}`` line of an annotated tag included. A failure, an origin that
        cannot be reached included, or a line of another shape fails the step: a tag nobody
        could look for is never free.
        """

        ref = f"refs/tags/{self.tag}"
        done = self._git("ls-remote", "--tags", REMOTE, ref)
        if done.returncode != 0:
            raise StepFailed(
                f"git ls-remote --tags {REMOTE} {ref} failed (exit {done.returncode}): "
                f"{_last_line(done.output)}; whether {self.tag} exists on {REMOTE} is unknown"
            )
        found: dict[str, str] = {}
        for line in done.stdout.splitlines():
            if not line.strip():
                continue
            object_id, _, name = line.strip().partition("\t")
            if not _is_commit_id(object_id) or not name:
                raise StepFailed(
                    f"git ls-remote --tags {REMOTE} {ref} answered {_one_line(line, 120)!r}, "
                    f"so whether {self.tag} exists on {REMOTE} is unknown"
                )
            found[name] = object_id
        return found.get(f"{ref}^{{}}") or found.get(ref)

    def _unpublished_build_note(self) -> str:
        """NF-2026-03197: the ledger's word on VERSION, read before any suite runs.

        A built line of VERSION for a commit other than HEAD, while no tag names VERSION, is
        an unpublished build: named here, never refused, and superseded by the receipt step.
        An installed line of VERSION is a published version, which the step refuses as
        release_receipt.py record would. A ledger that cannot be read fails the step;
        aiworkhub.sdlc_deploy_proof owns which line stands.
        """

        proof = _src_module("aiworkhub.sdlc_deploy_proof")
        try:
            entries = proof.load_release_ledger(self.root)
        except proof.ReleaseLedgerError as exc:
            raise StepFailed(
                f"{RELEASE_LEDGER} cannot be read ({exc}), so whether {self.version} was "
                "published is unknown"
            ) from None
        if proof.installed_line(entries, self.version) is not None:
            raise StepFailed(
                f"{RELEASE_LEDGER} holds an installed line of {self.version}: a published "
                "version is never rebuilt"
            )
        built = proof.standing_built(entries, self.version)
        if built is None:
            return ""
        commit = str(built.get("release_commit") or "")
        if commit and commit == self._read_head():
            return f"; {RELEASE_LEDGER} already holds the built line of {self.version} for HEAD"
        self.unpublished_build = built
        return (
            f"; unpublished build: {RELEASE_LEDGER} holds a built line of {self.version} for "
            f"{commit[:12] or 'no commit'} (built {built.get('built_at') or 'at an unknown time'}) "
            "that no tag names; the receipt supersedes it"
        )

    def _step_gh(self) -> str:
        """NF-2026-03197: with --push the tag waits for the CI that ci-watch reads through gh.

        gh missing or not logged in is then no skip but this step's failure, before any suite
        runs, as a tag made without that read would rest on a CI nobody saw.
        """

        if not self.options.push:
            raise StepSkipped("--push not given; nothing waits for CI")
        try:
            done = self._run(["gh", "auth", "status"], timeout=CI_WATCH_GH_TIMEOUT_SECONDS)
        except FileNotFoundError:
            raise StepFailed(
                f"gh is not installed, and with --push {self.tag} waits for the CI gh reads; "
                "install gh and run gh auth login, or cut without --push"
            ) from None
        except (OSError, subprocess.SubprocessError) as exc:
            raise StepFailed(
                f"gh auth status cannot run ({type(exc).__name__}: {_one_line(str(exc))}), and "
                f"with --push {self.tag} waits for the CI gh reads"
            ) from None
        if done.returncode != 0:
            raise StepFailed(
                f"gh auth status exited {done.returncode} ({_last_line(done.output)}): gh is "
                f"missing or not logged in, and with --push {self.tag} waits for the CI gh "
                "reads; install gh and run gh auth login, or cut without --push"
            )
        return (
            "gh is logged in; ci-watch reads the CI of the release commit with it before "
            f"{self.tag} is made"
        )

    def _step_wsl(self) -> str:
        if self.options.skip_wsl:
            raise StepSkipped("--skip-wsl")
        if not self.host.is_windows:
            raise StepFailed("the WSL suite runs from a Windows host; elsewhere pass --skip-wsl")
        if self.options.wsl_baseline is not None:
            self.baseline = load_wsl_baseline(self.options.wsl_baseline)
        python = self.options.wsl_python
        modules = ", ".join(WSL_SUITE_MODULES)
        self._require(
            self._wsl("--cd", str(self.root), "-e", python, "-c", WSL_IMPORT_PROBE),
            f"WSL {python} importing {modules}",
        )
        # The /mnt/ rule _step_wsl_tests applies, checked here as well: this step
        # is read-only and --dry-run runs it, so a scratch path outside /mnt/ stops
        # the cut before the bump and the release commit, not after them.
        scratch = self._wsl_scratch()
        return (
            f"WSL {python} imports {modules}; WSL names the scratch directory "
            f"{scratch}; the baseline lists {len(self.baseline)} node id(s)"
        )

    # -- the cut -----------------------------------------------------------

    def _step_bump(self) -> str:
        written: list[str] = []
        try:
            release_metadata.bump(self.root, self.version)
            # NF-2026-03222: the CHANGELOG.md section fills the three other release documents.
            note = ""
            try:
                projected = release_metadata.project_notes(self.root, self.version, write=True)
            except release_metadata.HighlightsMissing as missing:
                # Named, never silent: the preflight steps already refused a document that still
                # lacked this version, so a section without Highlights leaves hand-written ones.
                note = f"; no notes projected: {missing}"
            else:
                names = projected["written"]
                if isinstance(names, list) and names:
                    written = [str(name) for name in names]
                    note = f"; projected the CHANGELOG.md notes into {_listing(written)}"
        finally:
            # NF-2026-03193: recorded even when the bump raised, so what it wrote can be undone.
            self._record_bump(written)
        if self._head_carries_version():
            # NF-2026-03197: the release commit of a cut whose CI was red, or a fix on top of it.
            return (
                f"HEAD already carries {self.version} in every release file; nothing bumped{note}"
            )
        return (
            f"{release_metadata.CANONICAL_VERSION_FILE} and "
            f"{len(release_metadata.PROJECTION_FILES)} projections carry {self.version}{note}"
        )

    def _record_bump(self, written: Sequence[str]) -> None:
        """Record HEAD and the sha256 of each file the bump wrote, for _undo_stopped_bump.

        NF-2026-03193. A bump that changed nothing (the working version already VERSION, a local
        build's, NF-2026-02783) records nothing: the undo must never restore what a build wrote.
        A HEAD that is not a commit id records nothing either. A file that cannot be read is left
        out of the record, so the undo never restores it. CHANGELOG.md is never recorded.
        """

        path = self.scratch / BUMP_RECORD_NAME
        path.unlink(missing_ok=True)
        head = self._head_once()
        if self.current == self.version or head is None or not _is_commit_id(head):
            return
        files: dict[str, str] = {}
        for item in dict.fromkeys((*self._generated_files(), *written)):
            rel = _bump_relative(self.root, item)
            if rel is None or rel == "CHANGELOG.md":
                continue
            digest = _file_digest(self.root / rel)
            if digest is not None:
                files[rel] = digest
        payload = {
            "schema_id": BUMP_RECORD_SCHEMA_ID,
            "version": self.version,
            "head": head,
            "files": files,
        }
        _write_json_atomic(path, payload)

    def _step_metadata_check(self) -> str:
        result = release_metadata.check(self.root, tag=self.tag)
        if not result.get("ok"):
            mismatches = result.get("mismatches")
            pairs = sorted(mismatches.items()) if isinstance(mismatches, dict) else []
            raise StepFailed(
                "release metadata mismatches: "
                + _listing([f"{path}: {why}" for path, why in pairs])
            )
        return f"projections, tag and release documents all name {self.version}"

    def _decide_test_lane(self) -> None:
        """Set the target lists of the host and the WSL suite, and record why.

        The test-impact selection since the last release tag (``impact_map``) when the
        map vouches for every path changed since that tag (``_impact_targets``); otherwise
        the whole ``tests`` directory (``full_suite``) with the named reason. An unknown never
        selects less: every miss, raise or full-suite answer falls back. Both suites run
        that selection unless one resumes (NF-2026-00976, ``_resume``): in a rerun of this
        version after a failed cut, a suite whose record entry matches this cut's inputs
        runs the node ids that failed there plus the impact selection since the entry's
        commit, and test_selection names the ``resume`` lane when the host suite does.
        --full-suite never resumes but carries (NF-2026-03193); the notes' marker and
        unreadable notes neither; a suite whose
        resumed run pytest exits PYTEST_USAGE_ERROR for runs the normal selection instead
        (_abandon_resume). A suite that does not resume (no entry, or one skipped or
        dropped) and whose normal selection is the whole suite skips what its progress
        record holds as passed, unless the impact selection since the record's commit
        selects it again (NF-2026-01131, ``_carry``; NF-2026-01148, ``_resume_or_carry``).
        The reason string names a widened, resumed or carried selection, a skipped or
        dropped entry and an unusable record as well as a fallback; it is None only for the
        plain impact selection.
        """

        targets: tuple[str, ...] = ()
        base: str | None = None
        # NF-2026-03193: unreadable notes narrow nothing; --full-suite resumes nothing but carries.
        metadata = self._metadata_full_suite_reason()
        if self.options.full_suite:
            reason = "full_suite_flag"
        else:
            reason = metadata
        # Asked for everything, or notes that cannot be read: no record narrows that run.
        resumable = not reason
        carry_only = self.options.full_suite and not metadata
        if not reason:
            base = self._last_release_tag()
            if base is None:
                reason = "no_previous_tag"
            else:
                targets, reason = self._guarded_impact_targets(base)
                if not targets and not reason:
                    reason = "impact_map_selected_nothing"
        self.base_tag = base
        self.normal_lane = LANE_IMPACT_MAP if targets else LANE_FULL_SUITE
        self.normal_test_targets = targets or (FULL_SUITE_TARGET,)
        self.lane_notes = {"normal": reason}
        host: tuple[str, ...] = ()
        wsl: tuple[str, ...] = ()
        if resumable or carry_only:
            records, unusable = self._read_resume_records()
            host = self._resume_or_carry("host_tests", records, unusable, resume=resumable)
            if not self.options.skip_wsl:
                wsl = self._resume_or_carry("wsl_tests", records, unusable, resume=resumable)
        self.test_targets = host or self.normal_test_targets
        self.wsl_test_targets = wsl or self.normal_test_targets
        self._note_test_selection()

    def _resume_or_carry(
        self, step: str, records: Mapping[str, Any], unusable: str, *, resume: bool = True
    ) -> tuple[str, ...]:
        """What ``step`` resumes with (_resume), else ``()`` and what it carries (_carry).

        A step that does not resume -- the record has no entry for it, or one this cut skips
        or drops -- runs its normal selection, and its last run may have ended without a
        verdict, so its progress record may hold what that run finished (NF-2026-01131). An
        entry this cut cannot use never masks a newer record (NF-2026-01148): the step's
        lane note names the resume note, then the carry note, each only when there is one.
        """

        targets, note = self._resume(step, records, unusable) if resume else ((), "")
        if not targets:
            note = ";".join(part for part in (note, self._carry(step)) if part)
        self.lane_notes[step] = note
        return targets

    def _note_test_selection(self) -> None:
        """test_selection as the suites run now, again once a resumed run proves its entry
        stale (_abandon_resume) or a carried run collects nothing (_drop_carried): resume
        while the host suite resumes or carries (NF-2026-01131), else the normal lane; the
        host count, which only pytest knows for a carried run; each note in order, the
        normal selection's first."""

        carried = "host_tests" in self.carried
        lane = LANE_RESUME if "host_tests" in self.resumed or carried else self.normal_lane
        why = ";".join(note for note in self.lane_notes.values() if note)
        counted = lane != LANE_FULL_SUITE and not carried
        self.test_selection = {
            "lane": lane,
            "base_tag": self.base_tag,
            "selected_count": len(self.test_targets) if counted else None,
            "fallback_reason": _one_line(why) if why else None,
        }

    def _guarded_impact_targets(
        self, base: str, *, head_only: bool = False
    ) -> tuple[tuple[str, ...], str]:
        """``_impact_targets(base, head_only=...)``, with a raise as its named reason."""

        try:
            return self._impact_targets(base, head_only=head_only)
        except Exception as exc:  # a failed selector never narrows the run
            return (), f"selector_failed:{type(exc).__name__}"

    def _resume(
        self, step: str, records: Mapping[str, Any], unusable: str
    ) -> tuple[tuple[str, ...], str]:
        """What ``step`` resumes with from the resume record, and the reason string's note.

        ``((), "")`` without an entry for the step: the first cut of a version has none.
        With one whose inputs digest equals this cut's (``_resume_inputs``): the node ids
        that failed in the recorded run plus the impact selection since the entry's commit
        (``_impact_targets``), which vouches for every path changed since that commit as it
        does for those changed since a tag, so a map that does not describe that commit's
        tree, a selector that cannot answer or an unrunnable node falls back. An entry naming
        a failed node whose file is gone is stale: it leaves the record (_drop_resume_entry)
        and is ``((), "STEP_resume_dropped:failed_node_missing:FILE")``. Any other
        entry is ``((), "STEP_resume_skipped:WHY")``, and the step runs the normal selection.
        """

        def skipped(why: str) -> tuple[tuple[str, ...], str]:
            return (), f"{step}_resume_skipped:{why}"

        if unusable:
            return skipped(unusable)
        entry = records.get(step)
        if entry is None:
            return (), ""
        inputs = entry.get("inputs") if isinstance(entry, Mapping) else None
        since = inputs.get("since") if isinstance(inputs, Mapping) else None
        failed = inputs.get("failed") if isinstance(inputs, Mapping) else None
        if not isinstance(failed, list) or not all(isinstance(node, str) for node in failed):
            return skipped("record_invalid")
        if not _is_commit_id(since):
            return skipped("no_commit_recorded")
        if failed and not _rerunnable(failed):
            return skipped("failed_nodes_not_rerunnable")
        if entry.get("inputs_digest") != _resume_digest(self._resume_inputs(step, since, failed)):
            return skipped("inputs_digest_mismatch")
        # _rerunnable held each node's file to a path under tests/, so it joins the root.
        files = sorted({node.partition("::")[0] for node in failed})
        missing = next((file for file in files if not (self.root / file).is_file()), None)
        if missing is not None:
            return (), self._drop_resume_entry(step, f"failed_node_missing:{missing}")
        targets, reason = self._guarded_impact_targets(since, head_only=True)
        if not targets:
            return skipped(reason or "impact_map_selected_nothing")
        neighbours, _ = _impact_modules()
        tests, problem = neighbours._impact_tests(
            self.root, dict.fromkeys((*targets, *failed), ()), ()
        )
        if problem or not tests:
            return skipped(problem or "impact_map_selected_nothing")
        self.resumed[step] = (since, tuple(failed))
        note = f"{step}_resumed:since:{since[:12]}:failed:{len(failed)}"
        return tests, f"{note};{reason}" if reason else note

    def _read_resume_records(self) -> tuple[dict[str, Any], str]:
        """The resume record's entries by step, or ``({}, why)`` when it cannot be used.

        No record is no entry rather than a reason: the first cut of a version has none.
        """

        path = self.scratch / RESUME_RECORD
        try:
            with path.open("rb") as handle:
                raw = handle.read(MAX_RESUME_RECORD_BYTES + 1)
        except FileNotFoundError:
            return {}, ""
        except OSError as exc:
            return {}, f"record_unreadable:{type(exc).__name__}"
        if len(raw) > MAX_RESUME_RECORD_BYTES:
            return {}, f"record_over_{MAX_RESUME_RECORD_BYTES}_bytes"
        try:
            payload = json.loads(raw)
        except (ValueError, RecursionError):  # RecursionError: nested past json's depth
            return {}, "record_unreadable:invalid_json"
        steps = payload.get("steps") if isinstance(payload, dict) else None
        if not isinstance(steps, dict) or payload.get("schema_id") != RESUME_SCHEMA_ID:
            return {}, "record_schema_mismatch"
        return steps, ""

    def _resume_inputs(
        self, step: str, since: str | None, failed: Sequence[str]
    ) -> dict[str, Any]:
        """What one suite run's verdicts hold for, which keys its resume record entry.

        The version, the release tag the selection started from, the interpreter and the
        per-test limit, for the WSL suite also the baseline its verdict excuses failures
        by, for the host suite the sha256 of each untracked --allow-dirty path's bytes
        (NF-2026-03138: no key without one, so the entries of a cut without one keep their
        digest; None for a path that cannot be read, which no written entry holds), and the
        entry's own commit and failed node ids, so an edited entry matches no cut either.
        The WSL suite tests git archive HEAD, which holds no untracked path.
        """

        wsl = step == "wsl_tests"
        inputs: dict[str, Any] = {
            "step": step,
            "version": self.version,
            "base_tag": self.base_tag,
            "python": self.options.wsl_python if wsl else self.host.python,
            "timeout": PYTEST_TIMEOUT_SECONDS,
            "since": since,
            "failed": sorted(failed),
        }
        if wsl:
            known = "\n".join(sorted(self.baseline)).encode("utf-8")
            inputs["baseline"] = hashlib.sha256(known).hexdigest()
        elif self._untracked_once():
            inputs["untracked"] = self._untracked_digests()
        return inputs

    def _verdict(self, step: str, nodes: Sequence[str]) -> None:
        """Note what one whole suite run proved: every target passed but ``nodes``.

        A resumed run ran only the failed nodes and what changed since its record's commit,
        so it keeps that commit and adds the nodes that failed there (_write_resume_record).
        """

        since, earlier = self.resumed.get(step, (None, ()))
        self.verdicts[step] = (since, tuple(sorted({*earlier, *nodes})))

    def _write_resume_record(self) -> str:
        """Record each suite run's verdict for a rerun of this version; what the recovery
        line adds, ``""`` once every verdict is written.

        Called for a cut that failed after the bump. An entry names the commit whose tree
        its run is described by: a resumed run keeps its record's, any other names the
        release commit once the commit step made one, else HEAD (_head_commit), which is
        that run's tree but for the release files, all in the next selection's diff anyway.
        A host run with a dirty --allow-dirty path HEAD holds, or an untracked one it cannot
        read (_dirty_unvouched), tested a tree no commit holds, so it gets
        no entry and its earlier one goes too: the rerun runs the normal selection; the bytes
        of an untracked one key the entry instead (_resume_inputs, NF-2026-03138). An entry
        git names no commit for is still written, and the rerun's reason names it; a suite
        this cut did not run to a verdict keeps its entry unless it was dropped as stale
        (_drop_resume_entry). A record that cannot be written takes the one there with it
        (_store_resume_entries), and the recovery line says which happened.
        """

        records, unusable = self._read_resume_records()
        entries = {} if unusable else dict(records)
        for step in self.dropped:
            entries.pop(step, None)
        notes: list[str] = []
        head = self.release_commit if _is_commit_id(self.release_commit) else None
        asked = head is not None
        for step, (since, failed) in sorted(self.verdicts.items()):
            unvouched = self._dirty_unvouched() if step == "host_tests" else ()
            if unvouched:
                entries.pop(step, None)
                notes.append(
                    f"the host suite ran with {len(unvouched)} --allow-dirty path(s) "
                    "dirty that HEAD holds or that cannot be read, so a rerun runs its "
                    "normal selection"
                )
                continue
            if since is None:
                if not asked:
                    # The commit the host run's progress header named, if it asked already.
                    head, asked = self._head_once(), True
                since = head
            inputs = self._resume_inputs(step, since, failed)
            entries[step] = {"inputs": inputs, "inputs_digest": _resume_digest(inputs)}
        unwritten, kept = self._store_resume_entries(entries)
        record = self._relative(self.scratch / RESUME_RECORD)
        if kept:
            notes.append(
                f"the resume record {record} was not written ({unwritten}) and the one there "
                f"could not be removed ({kept}): delete it before a rerun"
            )
        elif unwritten:
            notes.append(
                f"the resume record {record} was not written ({unwritten}), so a rerun runs "
                "the normal selection"
            )
        return "; ".join(notes)

    def _head_commit(self) -> str | None:
        """HEAD's commit id through Host.runner, read as the commit step reads its own.

        None when git names none: a root without a .git of its own is no repository (git
        would answer for an enclosing one), git fails or prints no commit id, or the runner
        raises instead of answering.
        """

        if not (self.root / ".git").exists():
            return None
        try:
            done = self._git(*HEAD_COMMIT_ARGS)
        except (OSError, subprocess.SubprocessError):  # run_subprocess answers these itself
            return None
        text = done.stdout.strip() if done.returncode == 0 else ""
        return text if _is_commit_id(text) else None

    def _store_resume_entries(self, entries: Mapping[str, Any]) -> tuple[str, str]:
        """Write the resume record with ``entries``, atomically; ``("", "")`` once written.

        Else why not, and the record there goes too, best effort, so no rerun resumes from
        what it held: ``(why, "")`` once it is gone, ``(why, why_kept)`` while it stays.
        """

        path = self.scratch / RESUME_RECORD
        partial = path.with_name(f"{RESUME_RECORD}.partial")
        try:
            self.scratch.mkdir(parents=True, exist_ok=True)
            payload = {"schema_id": RESUME_SCHEMA_ID, "steps": dict(entries)}
            text = json.dumps(payload, indent=2, sort_keys=True) + "\n"
            partial.write_text(text, encoding="utf-8", newline="")
            os.replace(partial, path)
        except (OSError, RecursionError) as exc:  # RecursionError: a kept entry nested too deep
            with contextlib.suppress(OSError):
                partial.unlink(missing_ok=True)
            try:
                path.unlink(missing_ok=True)
            except OSError as stays:
                return _why(exc), _why(stays)
            return _why(exc), ""
        return "", ""

    def _drop_resume_entry(self, step: str, why: str) -> str:
        """Drop ``step``'s stale entry from the resume record; the reason string's note.

        A recorded failed node whose file is gone (_resume) or that pytest cannot find
        (_abandon_resume) makes the entry stale, so it leaves the record now and every
        record this cut writes later (_write_resume_record): no rerun resumes from it.
        """

        self.dropped.add(step)
        note = f"{step}_resume_dropped:{why}"
        records, unusable = self._read_resume_records()
        if unusable or step not in records:
            return note
        _, kept = self._store_resume_entries(
            {name: entry for name, entry in records.items() if name != step}
        )
        return f"{note}:record_kept:{kept}" if kept else note

    def _abandon_resume(self, step: str, why: str) -> None:
        """Run ``step``'s normal selection after pytest found a node of its entry gone."""

        self.resumed.pop(step, None)
        if step == "host_tests":
            self.test_targets = self.normal_test_targets
        else:
            self.wsl_test_targets = self.normal_test_targets
        self.lane_notes[step] = self._drop_resume_entry(step, why)
        self._note_test_selection()

    # -- progress records (NF-2026-01131) ------------------------------------

    def _streams(self, step: str, targets: Sequence[str]) -> bool:
        """Whether ``step``'s run of ``targets`` streams each node to its progress record.

        Only a run of the whole suite does, the ~29.6k-node run a kill or a stall costs the
        most, and in WSL only once WSL named the scratch directory (_wsl_scratch) whose file
        this host reads. Such a run, and only such a run, has that record's header written
        (_start_progress), names it to NODE_PROGRESS_PLUGIN (_record_name) and carries what
        an earlier record holds as passed (_carry). A narrowed run, a resumed one and every
        serial rerun load the plugin as well, but name an in-flight record of their own,
        which only a stall reads: none of them touches the progress record.
        """

        whole = tuple(targets) == (FULL_SUITE_TARGET,)
        return whole and (step != "wsl_tests" or self.wsl_scratch is not None)

    def _progress_path(self, step: str) -> Path:
        """``step``'s progress record as this host names it: in the scratch directory."""

        return self.scratch / _progress_name(step)

    def _record_name(self, step: str, nodes: Sequence[str] = ()) -> str:
        """The file name of the record ``step``'s run of ``nodes``, else of its targets, names.

        The whole-suite run (_streams) names its progress record (_progress_name). Any other
        run names an in-flight record of its own: a narrowed or a resumed run
        STEP_inflight.jsonl (NODE_IN_FLIGHT_SUFFIX), the serial rerun of ``nodes``
        STEP_rerun_inflight.jsonl (NODE_RERUN_IN_FLIGHT_SUFFIX). Each lies in the scratch
        directory, where _in_flight reads a WSL run's by its /mnt/ path too. The argv
        (_host_test_argv, _wsl_test_command) and the header (_start_record) both take the
        name from here.
        """

        targets = self.test_targets if step == "host_tests" else self.wsl_test_targets
        if not nodes and self._streams(step, targets):
            return _progress_name(step)
        return f"{step}{NODE_RERUN_IN_FLIGHT_SUFFIX if nodes else NODE_IN_FLIGHT_SUFFIX}"

    def _progress_inputs(
        self,
        step: str,
        since: str | None,
        passed: Sequence[str],
        excluded: Sequence[str] = (),
    ) -> dict[str, Any]:
        """What one suite run's progress record holds for, which keys its header.

        The inputs a resume record entry holds for (_resume_inputs), with the node ids the
        run carries as passed in place of the failed ones, so an edited header matches no
        cut either. A run that leaves nodes out by exact id (NF-2026-03403) names them
        under ``excluded``; without any the key is absent, as before.
        """

        inputs = self._resume_inputs(step, since, ())
        del inputs["failed"]
        inputs["passed"] = sorted(passed)
        if excluded:
            inputs["excluded"] = sorted(excluded)
        return inputs

    def _head_once(self) -> str | None:
        """HEAD's commit id as this cut found it (_head_commit), asked of git once a cut.

        Only the commit step moves HEAD, after the host suite ran, so the host run's header
        and a resume record entry of a cut without a release commit name the same commit.
        """

        if not self._head_asked:
            self._head, self._head_asked = self._head_commit(), True
        return self._head

    def _start_progress(self, step: str) -> None:
        """Write the header of ``step``'s progress record, which its run then appends to.

        The header names the commit the run's tree is described by: for the host suite HEAD
        (_head_once), but none with a dirty --allow-dirty path no commit and no digest
        vouches for (_dirty_unvouched, NF-2026-03138); for
        the WSL suite the release commit it archived. It lists the nodes the run carries as
        passed (_carry). A header that cannot be written fails the step: the plugin would
        append to the record already there, whose commit and inputs this run does not share.
        """

        if step == "host_tests":
            since = None if self._dirty_unvouched() else self._head_once()
        else:
            since = self.release_commit if _is_commit_id(self.release_commit) else None
        carried, left_out = self.carried.get(step, ()), self.left_out.get(step, ())
        inputs = self._progress_inputs(step, since, carried, left_out)
        _node_progress().write_header(self._progress_path(step), inputs, _resume_digest(inputs))

    def _start_record(self, step: str, nodes: Sequence[str] = ()) -> None:
        """Start the record ``step``'s run of ``nodes``, else of its targets, names.

        The whole-suite run's is its progress record, whose header _start_progress writes.
        Any other run's is an in-flight record of its own (_record_name), started afresh
        with a header that carries no node: the plugin appends that run's starts and
        finishes there, so a stall names what the run left running (_in_flight), and the
        progress record stays as the last whole-suite run left it for _carry, which never
        reads an in-flight record nor checks its digest. A WSL command names no record
        before WSL named the scratch directory (_wsl_test_command), so none is started then.
        A header that cannot be written fails the step, as _start_progress's does: the plugin
        would append to whatever record an earlier run left there.
        """

        name = self._record_name(step, nodes)
        if name == _progress_name(step):
            self._start_progress(step)
        elif step != "wsl_tests" or self.wsl_scratch is not None:
            inputs: dict[str, Any] = {"passed": []}
            _node_progress().write_header(self.scratch / name, inputs, _resume_digest(inputs))

    def _carry(self, step: str) -> str:
        """Carry what ``step``'s progress record holds as passed into its run; the note.

        Asked for a step that does not resume (_resume_or_carry), whose last run may have
        ended without a verdict, and only when its normal selection is the whole suite
        (_streams): else, without a record, or with one holding no node as passed, ``""``.
        A record that cannot be read whole, names no commit or whose inputs digest is not
        this cut's (_progress_inputs) carries nothing, ``STEP_progress_skipped:WHY``, and
        neither does one when the impact selection since its commit (_impact_targets)
        cannot answer, as for _resume. Otherwise the run skips each node the record holds
        as passed that this selection does not select again:
        ``STEP_progress_resumed:since:SHA:passed:COUNT``.
        """

        def skipped(why: str) -> str:
            return f"{step}_progress_skipped:{why}"

        if not self._streams(step, self.normal_test_targets):
            return ""
        record, why = _node_progress().read_record(self._progress_path(step))
        if record is None:
            return skipped(why) if why else ""
        if not record.passed:
            return ""
        since = record.inputs.get("since")
        if not _is_commit_id(since):
            return skipped("no_commit_recorded")
        if record.inputs_digest != _resume_digest(
            self._progress_inputs(step, since, record.carried, record.excluded)
        ):
            return skipped("inputs_digest_mismatch")
        targets, reason = self._guarded_impact_targets(since, head_only=True)
        if not targets:
            return skipped(reason or "impact_map_selected_nothing")
        carried = _unselected(sorted(record.passed), targets)
        if not carried:
            return ""
        self.carried[step] = tuple(carried)
        note = f"{step}_progress_resumed:since:{since[:12]}:passed:{len(carried)}"
        return f"{note};{reason}" if reason else note

    def _drop_carried(self, step: str, why: str) -> None:
        """Run ``step`` once more, carrying nothing, after its carried run collected nothing.

        Exit PYTEST_NO_TESTS_COLLECTED names no node's outcome, so the rerun skips nothing
        and its record starts over with no node carried.
        """

        self.carried.pop(step, None)
        self.lane_notes[step] = f"{step}_progress_dropped:{why}"
        self._note_test_selection()

    def _host_suite(self) -> Completed:
        """The host suite's run of its targets, the record it names started first.

        NF-2026-03413: pytest deletes an existing basetemp serially at its start, and a start
        after a crashed run (_continue_after_crash) finds the basetemps that run filled, so
        they are renamed aside before every start (move_aside), here at the one place.
        """

        self.basetemp_prune.move_aside()
        self._start_record("host_tests")
        return self._run(self._host_test_argv())

    def _wsl_suite(self, tree: PurePosixPath) -> Completed:
        """The WSL suite's run in ``tree``, the record it names started first."""

        self._start_record("wsl_tests")
        return self._wsl_in(tree, self._wsl_test_command())

    def _check_record(
        self, step: str, done: Completed, log: str
    ) -> tuple[Any, tuple[str, ...], str]:
        """``(record, crashed, why)``: what ``step``'s run left unfinished in its record.

        ``why`` is the text of the failure, ``""`` when the record holds each node the run
        collected as finished; ``crashed`` the nodes a crashed worker was running. A record
        that cannot be read whole, lacks its collected line or names more nodes than it
        counts raises StepFailed here. _require_finished and _continue_after_crash decide
        what an unfinished run means.

        NF-2026-01147: pytest exits 1 alike for a run whose tests failed and for one a crashed
        worker ended (XDIST_NO_RESTART_OPTION), and 0 for the latter when no node it ran
        failed: xdist reports the node that worker was running failed, in phase
        XDIST_CRASH_PHASE, or none when it crashed between two nodes, and what it had not
        handed out never runs, so no line of the record names it. The serial rerun of the
        failed nodes proves nothing about those, so a run that exits one of
        PYTEST_VERDICT_EXITS goes on to a verdict only when the record it streamed to
        (_record_name) counts the nodes the run collected and holds each as finished: none
        started and not finished, none a crashed worker's, none never started, which is the
        count less every node a line names. Else, and when that record cannot be read whole,
        lacks its collected line or names more nodes than it counts, the step fails here,
        naming how many, before any verdict: no resume record entry vouches for the rest, and
        a rerun of this version runs them again, a whole-suite run skipping only what its
        progress record holds as passed (_carry).
        """

        path = self.scratch / self._record_name(step)
        where = self._relative(path)
        exited = (
            f"{'WSL pytest' if step == 'wsl_tests' else 'pytest'} exited {done.returncode}: "
            f"{_last_line(done.output)} (log {log})"
        )
        record, why = _node_progress().read_record(path)
        if record is None:
            raise StepFailed(
                f"{exited}, but its record {where} cannot be read ({why or 'missing'}), so no "
                "node of the run is known to have finished"
            )
        if record.collected is None:
            raise StepFailed(
                f"{exited}, but its record {where} lacks the collected line, so how many nodes "
                "of the run never started is unknown"
            )
        outcomes = record.outcomes.items()
        crashed = [node for node, (_, when) in outcomes if when == XDIST_CRASH_PHASE]
        finished = len(record.outcomes) - len(crashed)
        # Every node a line names started; the rest of what the run collected never did.
        started = finished + len(record.in_flight) + len(crashed)
        never = record.collected - started
        if never < 0:
            raise StepFailed(
                f"{exited}, but its record {where} names {started} node(s) of a run that "
                f"collected {record.collected}, so which of them finished is unknown"
            )
        unfinished = [*record.in_flight, *crashed]
        if not unfinished and not never:
            return record, (), ""
        counts = (
            (len(record.in_flight), "started and never finished"),
            (len(crashed), "on a worker that crashed"),
            (never, "never started"),
        )
        kinds = ", ".join(f"{count} {kind}" for count, kind in counts if count)
        listed = f": {_listing(unfinished)}" if unfinished else ""
        message = (
            f"{exited}, but {len(unfinished) + never} of the {record.collected} node(s) the "
            f"run collected have no finished outcome in {where} ({kinds}); a rerun of this "
            f"version runs them again{listed}"
        )
        return record, tuple(crashed), message

    def _require_finished(self, step: str, done: Completed, log: str) -> tuple[str, ...]:
        """Fail ``step`` unless its run's record holds each node the run collected as finished.

        What _check_record finds unfinished fails the step with its text (NF-2026-01147).
        Returns the nodes the run's header left out by exact id (NF-2026-03403): they were
        not collected, so the count above never names them, and they are still owed to the
        serial rerun, not finished. WSL suites leave none out (out of scope).
        """

        record, _crashed, shortfall = self._check_record(step, done, log)
        if shortfall:
            raise StepFailed(shortfall)
        return record.excluded

    def _continue_after_crash(
        self, done: Completed, log: str
    ) -> tuple[Completed, str, str] | None:
        """NF-2026-03403: run the host suite once more after a run a crashed worker ended.

        Only for the whole-suite run that streamed its progress record (_streams) and whose
        record reads whole but names unfinished nodes (_check_record; an unreadable or
        uncounted record raises as before). HEAD has not moved inside the step, so what the
        record holds as passed is carried without an impact selection. The nodes a crashed
        worker was running are left out of the second run by exact id through the progress
        plugin, never by --deselect, which matches by prefix: they crash the next worker
        too, so the serial rerun runs them, and the record names them neither as passed nor
        carried. The first run's log keeps its own name. Once: a crash of the second run
        fails the step in _require_finished. ``None`` when nothing was unfinished.
        Otherwise ``(second run, its log, the note for the step's detail)``.
        """

        if not self._streams("host_tests", self.test_targets):
            return None
        record, crashed, shortfall = self._check_record("host_tests", done, log)
        if not shortfall:
            return None
        passed = tuple(sorted(record.passed))
        self.carried["host_tests"] = passed
        self.left_out["host_tests"] = crashed
        first_log = self._write_log("host_tests_crashed", done)
        note = f"host_tests_continued:passed:{len(passed)}"
        self.lane_notes["host_tests"] = ";".join(
            part for part in (self.lane_notes.get("host_tests", ""), note) if part
        )
        self._note_test_selection()
        second = self._host_suite()
        named = _listing(crashed) if crashed else "no node"
        text = (
            f"the run was ended by a crashed worker and continued once: crashed {named}, "
            f"{len(passed)} passed node(s) carried (first log {first_log})"
        )
        return second, self._write_log("host_tests", second), text

    def _metadata_full_suite_reason(self) -> str:
        """Why the release metadata requires the whole suite, else ``""``.

        The CHANGELOG [VERSION] notes naming ``full_suite_required`` mark the release;
        notes that cannot be read require it too.
        """

        try:
            notes = release_metadata.changelog_section(self.root, self.tag)
        except Exception as exc:  # unreadable metadata is never a narrowed run
            return f"release_metadata_unreadable:{type(exc).__name__}"
        return "release_metadata_full_suite_required" if FULL_SUITE_MARKER in notes else ""

    def _last_release_tag(self) -> str | None:
        """The nearest release tag on HEAD's first-parent history, else None.

        A release tag is ``v`` and a version release_metadata.RELEASE_TRIPLE matches. A
        nearer ``v0.13.9/hold`` or ``v0.13.10-rc1`` is none, and narrowing from it would
        leave out every change between the release and that tag: the globs admit exactly
        the release tags, so git's first-parent walk skips every other tag and the release
        tag behind it wins. What git answers is checked against the triple once more, and
        anything else is no base.
        """

        done = self._git(
            "describe",
            "--tags",
            "--abbrev=0",
            # v and three dot-separated parts that each start with a digit,
            "--match",
            "v[0-9]*.[0-9]*.[0-9]*",
            # nothing but digits between the dots and no fourth part,
            "--exclude",
            "v*[!0-9.]*",
            "--exclude",
            "*.*.*.*",
            # and no part with a leading 0 but a lone 0.
            "--exclude",
            "v0[0-9]*",
            "--exclude",
            "*.0[0-9]*",
            "--first-parent",
            "HEAD",
        )
        text = done.stdout.strip()
        if (
            done.returncode != 0
            or not text.startswith("v")
            or release_metadata.RELEASE_TRIPLE.fullmatch(text[1:]) is None
            or text == self.tag
        ):
            return None
        return text

    def _untracked_allowed(self, paths: Sequence[str]) -> frozenset[str]:
        """The ``paths`` that are dirty under --allow-dirty and absent from HEAD (NF-2026-02785).

        ``git ls-tree HEAD`` names each path HEAD holds: the WSL suite runs on ``git archive
        HEAD``, so a path outside it is in no tree that suite tests. When git cannot say, no
        path counts as absent, so each stays a changed path the map must describe.
        """

        candidates = frozenset(paths) & frozenset(self.dirty_allowed)
        if not candidates:
            return frozenset()
        return candidates & self._untracked_once()

    def _untracked_once(self) -> frozenset[str]:
        """The dirty --allow-dirty paths HEAD does not hold, asked of git once a cut
        (NF-2026-03138): the host run's header, its resume inputs, its resume record entry and
        each selection since a recorded commit (_untracked_allowed) all read this one answer.
        When git cannot say it is empty, so every path counts as held."""

        if self._untracked is not None:
            return self._untracked
        candidates = sorted(set(self.dirty_allowed))
        untracked: frozenset[str] = frozenset()
        if candidates:
            try:
                done = self._git("ls-tree", "-r", "--name-only", "-z", "HEAD", "--", *candidates)
            except (OSError, subprocess.SubprocessError):  # run_subprocess answers these itself
                done = None
            if done is not None and done.returncode == 0:
                held = {name for name in done.stdout.split("\0") if name}
                untracked = frozenset(candidates) - held
        self._untracked = untracked
        return untracked

    def _untracked_digests(self) -> dict[str, str] | None:
        """``{path: sha256 of its bytes}`` of each untracked --allow-dirty path, hashed once a
        cut, so every record names the bytes the run started with; None when one cannot be
        read, which no record vouches for (NF-2026-03138)."""

        if self._digests is not None:
            return self._digests[0]
        digests: dict[str, str] | None = {}
        for path in sorted(self._untracked_once()):
            digest = hashlib.sha256()
            try:
                with (self.root / path).open("rb") as handle:
                    while chunk := handle.read(UNTRACKED_HASH_CHUNK_BYTES):
                        digest.update(chunk)
            except OSError:
                digests = None
                break
            digests[path] = digest.hexdigest()
        self._digests = (digests,)
        return digests

    def _dirty_unvouched(self) -> tuple[str, ...]:
        """The dirty --allow-dirty paths no commit and no digest vouches for (NF-2026-03138).

        Each HEAD holds, and, when an untracked one cannot be read, every one. A host run
        with any of them gets no resume record entry and a header without a commit.
        """

        held = tuple(path for path in self.dirty_allowed if path not in self._untracked_once())
        if not held and self.dirty_allowed and self._untracked_digests() is None:
            return self.dirty_allowed
        return held

    def _impact_targets(
        self, base: str, *, head_only: bool = False
    ) -> tuple[tuple[str, ...], str]:
        """The selector's tests for ``base`` to the working tree plus the invariants.

        A whole-suite cut records the map, so the map normally describes a release tag's
        tree and records a path changed since then as ``base`` holds it (NF-2026-02335).
        A changed non-test path therefore keeps the map's edges when the map records it as
        the working tree or as ``base`` holds it. Two kinds of changed path need less:

        * a release document holds no code, so its map state is not asked; the selector
          still picks the tests that read it, unless its release text is its only change;
        * a file the version bump rewrites may be unmapped, or recorded as HEAD holds it,
          or recorded as anything when the bump is its only change since ``base`` (HEAD
          holds ``base``'s bytes; the worktree step found it clean before the bump).

        What only the release changed stays out of the diff the selector reads
        (NF-2026-01132): each file the bump is the only change of, and each release
        document whose text differs from ``base``'s in release text alone
        (``_release_text_only``). Each still counts as changed, and the RELEASE_TEXT_TESTS
        that exist run in its place; a release file with any other change stays in the diff.

        A changed path the map does not record otherwise has no edges, so the test modules
        that name it stand in for them (NF-2026-00976, ``referencing_tests``).

        Returns ``(tests, "")``, ``(tests, "impact_map_unmapped_referenced:PATH:COUNT")``
        when such paths widened the selection by COUNT test files, or ``((), reason)`` when
        the map is missing, a changed path no test names or the scan cannot decide, the map
        records stale another changed path, or it records an unchanged non-test path stale
        that the selector does not ignore (``is_ignored``: ``.scratch/`` is, NF-2026-01148)
        while the selector saw a change since ``base``; without one its picks are left out too.
        Every ``_impact_targets`` base works alike: a release tag, or the commit a resume
        record names (``_resume``). The selection always adds every
        ``accept_neighbour_tests.INVARIANT_TESTS`` file (the module size ratchet among
        them) and every changed test file; argv folding and the per-entry checks are
        that module's ``_impact_tests``.

        ``head_only`` (a resume or carry from a recorded commit, NF-2026-02785) leaves each
        --allow-dirty path HEAD does not hold out of the map check (``_untracked_allowed``):
        the recorded verdicts describe commits, and no commit holds it. A dirty path HEAD
        does hold, or an untracked one outside --allow-dirty, is checked as before.

        NF-2026-03403: with ``head_only`` and every path the selector saw changed since
        ``base`` a test module, the map's drift on the other paths says nothing about them, so
        it no longer refuses with impact_map_stale_dependency. The selection is those test
        files whole, the tests the selector picked for them, the test modules that name one
        of them (``referencing_tests``; an undecided answer falls back to the refusal) and
        the invariants. Any other changed path, or ``head_only`` false, keeps the rule. The
        WSL suite is out of scope.
        """

        neighbours, impact = _impact_modules()
        generated = self._generated_files()
        at_head = self._blob_digests(impact, "HEAD", generated)
        at_base = self._blob_digests(impact, base, generated)
        bump_only = {path for path, digest in at_head.items() if at_base.get(path) == digest}
        # The version literal is module-level code and tests/conftest.py imports aiworkhub,
        # so the selector would answer the bump alone with every test file; with the release
        # documents and the other files the bump rewrites in its diff, the 0.13.24 and
        # 0.13.25 selections were every test file as well (NF-2026-01132). What only the
        # release changed stays out of the diff the selector reads: each file the bump is the
        # only change of, and each release document whose only change is its release text.
        # Any other change to one of them keeps it in, and the selector reads it as before.
        held_out = sorted({*bump_only, *self._release_text_only(impact, base)})
        diff_paths = (".", *(f":(exclude){path}" for path in held_out)) if held_out else ()
        if self.host.impact_selector is not None:
            result = self.host.impact_selector(self.root, base)
        else:
            result = impact.select_tests(self.root, base, paths=diff_paths)
        if result.full_suite_required:
            return (), "selector_full_suite:" + ";".join(result.full_suite_reasons)
        payload, problem = impact.load_map(impact.map_directory(self.root) / impact.MAP_FILE_NAME)
        digests = payload.get("digests") if payload is not None else None
        if not isinstance(digests, Mapping):
            return (), f"impact_map_unavailable:{problem or 'map_schema_mismatch'}"
        # Each file left out of the selector's diff changed all the same.
        changed = sorted({*result.changed_paths, *held_out})
        # NF-2026-02785: a path of the working tree that HEAD does not hold, passed through
        # --allow-dirty, is in no tree the recorded commit's verdicts describe, so a run that
        # resumes from one (head_only) does not ask the map about it.
        outside = self._untracked_allowed(changed) if head_only else frozenset()
        # A changed test file runs whole whatever the map records of it and a release
        # document holds no code, so only the other changed paths need the map's edges.
        states = {
            path: neighbours._map_state(self.root, digests, path)
            for path in changed
            if not impact.is_test_module(path)
            and path not in release_metadata.RELEASE_DOCUMENTS
            and path not in outside
        }
        unmapped = [
            path for path, state in states.items() if state == "unmapped" and path not in generated
        ]
        # NF-2026-00976: the map has no edges for an unmapped path, so the test modules that
        # name it stand in for them; a path no test names, or a tests/ tree the scan cannot
        # read whole, still runs the whole suite.
        referencing: dict[str, tuple[str, ...]] = {}
        if unmapped:
            referencing, unknown = referencing_tests(
                self.root, unmapped, impact.is_test_module, workers=self.workers
            )
            if unknown:
                return (), unknown
        stale = [path for path, state in states.items() if state not in ("", "unmapped")]
        at_base.update(self._blob_digests(impact, base, stale))
        # at_head holds generated files only: no other path is accepted on a HEAD match.
        stale = [
            path
            for path in stale
            if path not in bump_only and digests[path] not in (at_base.get(path), at_head.get(path))
        ]
        if stale:
            return (), f"impact_map_stale:{stale[0]}"
        # NF-2026-03322: with nothing changed since ``base`` but by the release itself, no edge
        # of the map is needed. Only a whole suite that finished records the map, so the rerun
        # of a cut whose suite did not finds an older one, whose drift since then says nothing
        # about ``base``: it neither picks a test nor refuses the selection.
        since_base = bool(result.changed_paths)
        # NF-2026-03403: a change of test modules alone makes no dependency of the map stale.
        only_tests = (
            head_only
            and since_base
            and all(impact.is_test_module(path) for path in result.changed_paths)
        )
        drifted = ""
        for path in sorted(set(digests) - set(changed)) if since_base else ():
            # Untracked scratch is no dependency: a map recorded before NF-2026-01148 holds
            # the suite's tmp_path reads under .scratch/, which every cut's basetemp rewrites.
            if impact.is_test_module(path) or impact.is_ignored(path):
                continue
            if neighbours._map_state(self.root, digests, path):
                if not only_tests:
                    return (), f"impact_map_stale_dependency:{path}"
                drifted = path
                break
        named: dict[str, tuple[str, ...]] = {}
        if drifted:
            # No test need name a changed test module; an undecided scan is today's refusal.
            named, unknown = referencing_tests(
                self.root,
                list(result.changed_paths),
                impact.is_test_module,
                workers=self.workers,
                unreferenced_ok=True,
            )
            if unknown:
                return (), f"impact_map_stale_dependency:{drifted}"
        entries: dict[str, tuple[str, ...]] = dict(result.selected) if since_base else {}
        for test, reasons in (*referencing.items(), *named.items()):
            entries.setdefault(test, reasons)
        for test in neighbours.INVARIANT_TESTS:
            entries.setdefault(test, ("invariant",))
        for path in changed:
            if impact.is_test_module(path) and (self.root / path).is_file():
                entries.setdefault(path, ("changed_test",))
        if held_out:
            # In place of what the selector's diff left out: the tests asserting its text.
            for test in RELEASE_TEXT_TESTS:
                if (self.root / test).is_file():
                    entries.setdefault(test, ("release_text",))
        tests, problem = neighbours._impact_tests(self.root, entries, ())
        if problem or not unmapped:
            return tests, problem
        # Narrowed, but not by the map alone: the reason string names the widening.
        more = f"+{len(unmapped) - 1}" if len(unmapped) > 1 else ""
        return tests, f"impact_map_unmapped_referenced:{unmapped[0]}{more}:{len(referencing)}"

    def _release_text_only(self, impact: ModuleType, base: str) -> set[str]:
        """The release documents whose only change since ``base`` is their release text.

        One whose working-tree text differs from its blob at ``base`` while the two are
        equal without what a release of this version writes there
        (release_metadata.without_release_text). A document added since ``base``, an
        unreadable rev or file and bytes that are not UTF-8 are none: the selector reads
        those as before.
        """

        documents = release_metadata.RELEASE_DOCUMENTS
        try:
            blobs = impact.read_blobs(self.root, base, documents)
        except Exception:  # an unreadable rev relaxes nothing: the selector reads them all
            return set()
        strip = release_metadata.without_release_text
        only: set[str] = set()
        for path in documents:
            old = blobs.get(path)
            try:
                new = (self.root / path).read_bytes()
                if old is None or impact.content_digest(old) == impact.content_digest(new):
                    continue  # added since base, or unchanged: not release text alone
                before, after = (data.decode("utf-8") for data in (old, new))
            except (OSError, UnicodeDecodeError):
                continue
            if strip(path, before, self.version) == strip(path, after, self.version):
                only.add(path)
        return only

    def _blob_digests(self, impact: ModuleType, rev: str, paths: Sequence[str]) -> dict[str, str]:
        """The map's digest of each path's blob at ``rev``; a path without a blob has none."""

        try:
            blobs = impact.read_blobs(self.root, rev, paths)
        except Exception:  # an unreadable rev relaxes nothing: the working tree's answer stands
            return {}
        return {
            path: impact.content_digest(data) for path, data in blobs.items() if data is not None
        }

    def _step_host_tests(self) -> str:
        # NF-2026-03054: the commit this run's suite is about to vouch for; the package and
        # commit steps refuse once HEAD is anything else. Set here, per run, never resumed.
        self.tested_head = None
        head = self._read_head()
        if not _is_commit_id(head):
            raise StepFailed(
                f"{RELEASE_CUT_HEAD_MOVED}: git rev-parse HEAD answered "
                f"{head or 'nothing'}, not a commit id, so the tested commit is unknown"
            )
        self.tested_head = head
        self.scratch.mkdir(parents=True, exist_ok=True)
        self._decide_test_lane()
        done = self._host_suite()
        if done.returncode in STALE_NODE_EXITS and "host_tests" in self.resumed:
            # NF-2026-00976: pytest found no recorded node, so the entry is stale.
            self._write_log("host_tests_resumed", done)
            self._abandon_resume("host_tests", f"pytest_exit_{done.returncode}")
            done = self._host_suite()
        elif done.returncode == PYTEST_NO_TESTS_COLLECTED and "host_tests" in self.carried:
            # NF-2026-01131: a carried run that collected nothing is no verdict either.
            self._write_log("host_tests_carried", done)
            self._drop_carried("host_tests", f"pytest_exit_{done.returncode}")
            done = self._host_suite()
        log = self._write_log("host_tests", done)
        owed: tuple[str, ...] = ()
        continued = ""
        if done.returncode in PYTEST_VERDICT_EXITS:
            # NF-2026-01147: a run a crashed worker ended exits 1 as well, leaving nodes
            # unrun, and the serial rerun below never vouches for those. NF-2026-03403: the
            # whole-suite run goes on once by itself, then owes the crashed nodes to that rerun.
            again = self._continue_after_crash(done, log)
            if again is not None:
                done, log, continued = again
            if done.returncode in PYTEST_VERDICT_EXITS:
                owed = self._require_finished("host_tests", done, log)
        cores = max(1, int(self.host.cpu_count or 1))
        detail = f"{_last_line(done.output)} with {self.workers} worker(s) on {cores} core(s)"
        if continued:
            detail = f"{detail}; {continued}"
        if done.returncode == 0 and not owed:
            self._verdict("host_tests", ())
            return detail
        # Exit 1 names failed tests; any other exit is no verdict about a node. One
        # serial rerun of those nodes, and of the ones a crashed worker left out of this
        # run, tells full-load time bounds from a real failure.
        failed = failing_node_ids(done.output) if done.returncode == 1 else []
        nodes = [*dict.fromkeys([*failed, *owed])]
        if done.returncode not in PYTEST_VERDICT_EXITS or not _rerunnable(nodes):
            raise StepFailed(
                f"pytest exited {done.returncode}: {_last_line(done.output)} (log {log})"
                + (f"; {continued}" if continued else "")
            )
        self._verdict("host_tests", nodes)
        self._start_record("host_tests", nodes)
        # NF-2026-03413: the serial rerun's br is renamed aside as _host_suite's b is.
        self.basetemp_prune.move_aside()
        redone = self._run(self._host_test_argv(nodes))
        rerun_log = self._write_log("host_tests_rerun", redone)
        if redone.returncode != 0:
            raise StepFailed(
                f"the serial rerun of {len(nodes)} failed node(s) exited {redone.returncode}: "
                f"{_listing(nodes)} (logs {log}, {rerun_log})"
                + (f"; {continued}" if continued else "")
            )
        return f"{detail}; {len(nodes)} failed node(s) passed alone: {', '.join(nodes)}"

    def _refuse_untested_head(self, before: str) -> None:
        """NF-2026-03054: refuse when HEAD is not the commit host_tests started on.

        The suite vouches for the bytes of that commit only; a commit that landed since
        would ride into the VSIX or the release commit untested.
        """

        self._refuse_moved_head(
            self.tested_head,
            since="the commit host_tests started on",
            before=before,
            outcome="nothing packaged or committed",
        )

    def _step_package(self) -> str:
        self._refuse_untested_head("the package")
        done = self._run(self._package_argv())
        log = self._write_log("package", done)
        if done.returncode != 0:
            raise StepFailed(
                f"npm run package exited {done.returncode}: {_last_line(done.output)} (log {log})"
            )
        vsix = self.root / self.vsix
        if not vsix.is_file() or vsix.stat().st_size <= 0:
            raise StepFailed(f"npm run package did not produce {self.vsix}")
        return f"{self.vsix}, {vsix.stat().st_size} bytes"

    def _step_commit(self) -> str:
        self._refuse_untested_head("the release commit")
        if self._head_carries_version():
            # NF-2026-03197: no empty release commit; HEAD, which host_tests tested, is it.
            # Named before its sha is read, as below.
            self.release_commit = "HEAD"
            self.release_commit = self._read_head()
            what = (
                f"HEAD {self.release_commit} already carries {self.version} in every release "
                "file; it is the release commit, nothing committed"
            )
        else:
            self._require(self._git(*self._commit_args()), "git commit")
            # Named before its sha is read, so a failure from here on still reports it.
            self.release_commit = f"'release: {self.version}'"
            self.release_commit = self._read_head()
            what = (
                f"{self.release_commit} 'release: {self.version}' of "
                f"{len(self._release_files())} release path(s)"
            )
        # NF-2026-02742: the map this cut's whole-suite run recorded describes the release
        # commit, which exists only now; re-verified against it, it gets recorded_head.
        stamped, why = stamp_impact_head(self.root, self.release_commit)
        note = ""
        if stamped:
            note = f"; test-impact map recorded_head {stamped}"
        elif why != "not_verified":
            note = f"; test-impact map recorded_head not stamped ({why})"
        return f"{what}{note}"

    def _wsl_scratch(self) -> PurePosixPath:
        """The scratch directory as WSL names it (``wslpath -a``), refused unless under /mnt/."""

        relative = self._relative(self.scratch)
        done = self._require(
            self._wsl("-e", "wslpath", "-a", str(self.scratch)), f"wslpath -a {relative}"
        )
        text = done.stdout.strip()
        linux = PurePosixPath(text)
        suffix = PurePosixPath(relative).parts
        if (
            text.splitlines() != [text]
            or not text.startswith(WSL_MOUNT_ROOT)
            or ".." in linux.parts
            or linux.parts[-len(suffix) :] != suffix
        ):
            raise StepFailed(
                f"WSL names {relative} {text!r}, not a path under {WSL_MOUNT_ROOT} ending in "
                f"{relative}; nothing is cleared or run there"
            )
        # NF-2026-01131: the WSL suite names its progress record under this path, only
        # once it passed the /mnt/ rule (_wsl_test_command).
        self.wsl_scratch = linux
        return linux

    def _step_wsl_tests(self) -> str:
        if self.options.skip_wsl:
            raise StepSkipped("--skip-wsl")
        self.scratch.mkdir(parents=True, exist_ok=True)
        # Translated once here, with the same /mnt/ rule the wsl preflight already
        # applied before any commit. Every WSL command below names only absolute
        # paths and runs behind a cd guard, so a directory WSL cannot enter stops
        # the command instead of running it in ~. The archive stays in the scratch,
        # where Windows git writes it and tar reads it once; the tree the suite works
        # in for the whole run lies on the Linux filesystem (wsl_tree).
        scratch = self._wsl_scratch()
        tree, archive = self.wsl_tree, scratch / "head.tar"
        clear = (
            "rm",
            "-rf",
            "--",
            str(tree),
            str(archive),
            str(self.wsl_basetemp),
            str(self.wsl_shim_dir),
        )
        self._require(self._wsl_in(scratch, clear), "clearing the previous WSL tree")
        try:
            output = self.scratch / "head.tar"
            archived = self._git(
                "archive",
                "--format=tar",
                f"--output={output}",
                "HEAD",
                timeout=LONG_GIT_TIMEOUT_SECONDS,
            )
            if archived.returncode != 0 or not output.is_file():
                raise StepFailed(
                    f"git archive HEAD failed (exit {archived.returncode}): "
                    f"{_last_line(archived.output)}"
                )
            self._require(
                self._wsl_in(scratch, ("mkdir", "--", str(tree))), "creating the WSL tree"
            )
            self._require(
                self._wsl_in(scratch, ("tar", "-xf", str(archive), "-C", str(tree))),
                "extracting HEAD in WSL",
            )
            self._commit_wsl_tree(tree)
            done = self._wsl_suite(tree)
            if done.returncode in STALE_NODE_EXITS and "wsl_tests" in self.resumed:
                # NF-2026-00976: pytest found no recorded node, so the entry is stale.
                self._write_log("wsl_tests_resumed", done)
                self._abandon_resume("wsl_tests", f"pytest_exit_{done.returncode}")
                done = self._wsl_suite(tree)
            elif done.returncode == PYTEST_NO_TESTS_COLLECTED and "wsl_tests" in self.carried:
                # NF-2026-01131: a carried run that collected nothing is no verdict either.
                self._write_log("wsl_tests_carried", done)
                self._drop_carried("wsl_tests", f"pytest_exit_{done.returncode}")
                done = self._wsl_suite(tree)
            return self._wsl_verdict(done, self._write_log("wsl_tests", done), tree)
        finally:
            # WSL removes the tree, the archive and pytest's basetemp, pass or fail.
            # A failed removal leaves only git-ignored scratch and /tmp directories
            # behind and never changes the verdict.
            self._wsl_in(scratch, clear)

    def _commit_wsl_tree(self, tree: PurePosixPath) -> None:
        """Make the extracted tree a repository whose one commit holds every archived file.

        ``git archive`` carries no .git, so without this the suite's tests that run git
        against the checkout (tests/test_retry_finalization_host_lane_nf01030.py) fail
        as noise on every cut. Each of WSL_TREE_GIT_COMMANDS runs behind the tree's cd
        guard, and the first that fails stops the step with its whole stderr: git often
        prints a hint after the line that names the cause.
        """

        for argv in WSL_TREE_GIT_COMMANDS:
            done = self._wsl_in(tree, argv)
            if done.returncode != 0:
                raise StepFailed(
                    f"{shlex.join(argv)} in the WSL tree failed (exit {done.returncode}): "
                    f"{_one_line(done.stderr) or _last_line(done.output)}"
                )

    def _wsl_verdict(self, done: Completed, log: str, tree: PurePosixPath) -> str:
        summary = _last_line(done.output)
        if done.returncode in PYTEST_VERDICT_EXITS:
            # NF-2026-01147: a run a crashed worker ended exits 1 as well, leaving nodes
            # unrun, and neither the baseline nor the serial rerun below vouches for those.
            self._require_finished("wsl_tests", done, log)
        if done.returncode == 0:
            self._verdict("wsl_tests", ())
            return f"WSL suite passed: {summary}"
        if done.returncode == WSL_SHIM_FAILED:
            raise StepFailed(
                f"the failing CLI shims could not be written to {self.wsl_shim_dir}, so the "
                f"WSL suite did not start (exit {done.returncode}): {summary} (log {log})"
            )
        if done.returncode != 1:
            raise StepFailed(f"WSL pytest exited {done.returncode}: {summary} (log {log})")
        failing = failing_node_ids(done.output)
        if not failing:
            raise StepFailed(f"WSL pytest exited 1 without naming a failing node id (log {log})")
        new = [node for node in failing if node not in self.baseline]
        if new:
            stopped = f"{len(new)} WSL failure(s) not in the baseline: {_listing(new)}"
            if not _rerunnable(new):
                raise StepFailed(f"{stopped} (log {log})")
            # Every other target passed or failed in the baseline, which the verdict excuses.
            self._verdict("wsl_tests", new)
            self._start_record("wsl_tests", new)
            redone = self._wsl_in(tree, self._wsl_test_command(new))
            rerun_log = self._write_log("wsl_tests_rerun", redone)
            if redone.returncode != 0:
                raise StepFailed(f"{stopped} (logs {log}, {rerun_log})")
            return (
                f"{len(new)} WSL failure(s) passed alone: {', '.join(new)}; "
                f"{len(failing) - len(new)} failure(s) in the baseline: {summary}"
            )
        self._verdict("wsl_tests", ())
        return f"{len(failing)} WSL failure(s), each in the baseline: {summary}"

    def _step_receipt(self) -> str:
        self._require(self._run(self._receipt_argv()), "release_receipt.py record")
        note = ""
        if self.unpublished_build is not None:
            # NF-2026-03197: release_receipt.py appended a built line naming the one it replaces.
            replaced = str(self.unpublished_build.get("release_commit") or "")[:12]
            note = f"; it supersedes the unpublished build of {replaced or 'an unknown commit'}"
        return f"built receipt for {self.version} appended to {RELEASE_LEDGER}{note}"

    def _step_tag(self) -> str:
        """Tag vVERSION on the release commit, as before; with --push only after ci-watch.

        NF-2026-03197: with --push the tag waits until ci-watch saw the CI of the pushed
        release commit green, so a red or unsettled CI leaves none. A tag that already names
        the release commit (a rerun continuing here) is kept; one on another commit fails the
        step, as no step moves a tag.
        """

        if self.options.push and CI_WATCH_STEP not in self.tail_done:
            raise StepFailed(
                f"no green CI of the release commit was seen, so {self.tag} is not created"
            )
        self._refuse_moved_head(
            self.release_commit,
            since="the release commit",
            before="the tag",
            outcome=f"{self.tag} not created",
        )
        target = self._tag_target()
        if target is not None and target == self.release_commit:
            return f"tag {self.tag} already names {target[:12]}; kept"
        if target is not None:
            raise StepFailed(
                f"tag {self.tag} names {target[:12]}, not the release commit "
                f"{str(self.release_commit)[:12]}; no step moves a tag"
            )
        self._require(self._git("tag", self.tag), f"git tag {self.tag}")
        return f"tagged {self.tag}"

    def _tag_target(self) -> str | None:
        """The commit tag vVERSION names, None when there is no such tag; unknown fails."""

        done = self._git("rev-parse", "--verify", "--quiet", f"refs/tags/{self.tag}^{{commit}}")
        target = done.stdout.strip()
        if done.returncode == 0 and _is_commit_id(target):
            return target
        if done.returncode != 1 or target:
            raise StepFailed(
                f"which commit tag {self.tag} names is unknown (git rev-parse exit "
                f"{done.returncode}: {_last_line(done.output)})"
            )
        return None

    def _read_head(self) -> str:
        """The id HEAD names now; a failed read raises, never answers."""

        return self._require(self._git(*HEAD_COMMIT_ARGS), "git rev-parse HEAD").stdout.strip()

    def _refuse_moved_head(
        self, recorded: str | None, *, since: str, before: str, outcome: str
    ) -> None:
        """NF-2026-02865, NF-2026-03054: refuse to go on when HEAD is not ``recorded``.

        An accept (manual or auto) that lands between the commit the cut tested (``since``)
        and ``before`` would ship untested and absent from the notes. The step fails
        naming ``release_cut_in_progress`` and both ids. An unknown answer, an unreadable
        HEAD or no recorded id never goes on.
        """

        if not _is_commit_id(recorded):
            raise StepFailed(
                f"{RELEASE_CUT_HEAD_MOVED}: no id of {since} was recorded, so HEAD "
                f"cannot be checked; {outcome}"
            )
        head = self._read_head()
        if head != recorded:
            raise StepFailed(
                f"{RELEASE_CUT_HEAD_MOVED}: HEAD moved from {since} {recorded} to "
                f"{head or 'an unreadable id'} before {before}, so a commit the cut never "
                f"tested or noted would ship in {self.tag}; {outcome}, "
                "wait for the accept to finish and rerun the cut"
            )

    # -- the first-contact replays (scripts/first_contact_canary.py --replay) ---

    def _first_contact_baselines(self) -> list[Path]:
        """Every tracked baseline artifact, sorted; none when the directory is absent."""

        folder = self.root.joinpath(*FIRST_CONTACT_BASELINE_PARTS)
        return sorted(folder.glob("*.json")) if folder.is_dir() else []

    def _first_contact_replays(self) -> list[tuple[Path, str, Path]]:
        """(baseline, corpus id, source clone) of each baseline, all checked before any runs.

        The canary owns what a replayable artifact is (``load_replay``), so this script
        restates none of it. A baseline that cannot be replayed, or whose clone is missing,
        fails the step: an unreadable baseline never turns the gate off.
        """

        canary = _load_sibling("first_contact_canary")
        replays: list[tuple[Path, str, Path]] = []
        for baseline in self._first_contact_baselines():
            name = self._relative(baseline)
            try:
                artifact = canary.load_replay(baseline)
            except canary.Refused as exc:
                raise StepFailed(f"{name} cannot be replayed: {exc}") from None
            corpus_id = artifact.get("corpus_id")
            if not isinstance(corpus_id, str) or not FIRST_CONTACT_CORPUS_ID.fullmatch(corpus_id):
                raise StepFailed(
                    f"{name} names no usable corpus_id ({corpus_id!r}), so it has no clone to replay in"
                )
            clone = self.root.joinpath(*FIRST_CONTACT_SOURCE_PARTS, corpus_id)
            if not clone.is_dir():
                url = artifact.get("repository_url") or "its recorded URL (the baseline names none)"
                raise StepFailed(
                    f"first-contact corpus {corpus_id} has no clone in {self._relative(clone)}: "
                    f"git clone {url} there and check out {artifact['repository_revision']}, "
                    "or pass --skip-first-contact"
                )
            replays.append((baseline, corpus_id, clone))
        return replays

    def _first_contact_gate(self) -> list[tuple[Path, str, Path]]:
        """The replays both first-contact steps act on (_first_contact_replays), or the skip.

        --skip-first-contact and a repository without baselines skip both steps, each
        with the same reason.
        """

        if self.options.skip_first_contact:
            raise StepSkipped("--skip-first-contact")
        if not self._first_contact_baselines():
            raise StepSkipped(f"no baselines under {'/'.join(FIRST_CONTACT_BASELINE_PARTS)}")
        return self._first_contact_replays()

    def _step_first_contact(self) -> str:
        """Check that each tracked first-contact baseline parses and its clone exists.

        Preflight, so a missing clone or an unreadable baseline stops the cut before the
        bump; the replays themselves run once both suites passed (NF-2026-03138,
        _step_first_contact_replay), in this run and in --dry-run alike never here.
        """

        replays = self._first_contact_gate()
        names = ", ".join(corpus_id for _, corpus_id, _ in replays)
        return f"nothing replayed yet: {len(replays)} baseline(s) parse and their clones exist ({names})"

    def _step_first_contact_replay(self) -> str:
        """Replay each tracked first-contact baseline; a regression or a failed step fails the cut.

        Token-free: the replay never passes --with-card. It runs after wsl_tests, so a cut
        whose suite fails runs none, and its failure lies after the commit step: the
        recovery line restores the release commit and both suites' verdicts reach the
        resume record (NF-2026-03138).
        """

        replays = self._first_contact_gate()
        # One after another, never together: each run's index already uses every core but
        # the headroom (parallelism rule), so two at once would only slow both.
        findings = [self._replay_first_contact(*replay) for replay in replays]
        return f"{len(replays)} replay(s) show no regression: {'; '.join(findings)}"

    def _replay_first_contact(self, baseline: Path, corpus_id: str, clone: Path) -> str:
        out = self.scratch / f"first_contact_{corpus_id}.json"
        verdict = self.scratch / f"first_contact_{corpus_id}{FIRST_CONTACT_VERDICT_SUFFIX}"
        # NF-2026-03193: a corpus with a passed verdict for this tree and corpus digest is not
        # replayed again; a failed or unfinished corpus never leaves a verdict to reuse.
        key = self._first_contact_key(baseline, clone)
        if key is not None and self._passed_verdict(verdict, key):
            return f"{corpus_id}: passed verdict reused for tree {key['tree'][:12]}"
        verdict.unlink(missing_ok=True)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.unlink(missing_ok=True)  # a stale artifact is never read as this run's
        # No fixed limit (NF-2026-03193): run_subprocess ends the replay only once it has printed
        # nothing new for STALL_BUDGET_SECONDS, and the failure below names the corpus.
        done = self._run(
            [
                self.host.python,
                FIRST_CONTACT_SCRIPT,
                "--replay",
                self._relative(baseline),
                "--source",
                self._relative(clone),
                "--out",
                self._relative(out),
            ]
        )
        result = self._read_json(out)
        problems = self._first_contact_problems(result)
        if done.returncode != 0 or problems:
            exited = f" exited {done.returncode}" if done.returncode != 0 else ""
            if not problems:
                problems = [_last_line(done.output)]
            raise StepFailed(f"first_contact replay of {corpus_id}{exited}: {'; '.join(problems)}")
        if key is not None:
            _write_json_atomic(
                verdict,
                {"schema_id": FIRST_CONTACT_VERDICT_SCHEMA_ID, "corpus_id": corpus_id, "state": "passed", **key},
            )
        replay = result.get("replay") if isinstance(result, dict) else None
        improved = len(replay.get("improvements") or []) if isinstance(replay, dict) else 0
        return f"{corpus_id}: no regression, {improved} improvement(s)"

    def _first_contact_key(self, baseline: Path, clone: Path) -> dict[str, str] | None:
        """What a replay's verdict is keyed by (NF-2026-03193), or None when any part is unknown.

        The tree HEAD names is the key that matters: a retry after a reset re-commits the same
        bytes under a new commit id, which a commit-only key would never match. The commit under
        test is recorded beside it, and the corpus digest covers the baseline's bytes and the
        clone's commit. Unknown anything runs the replay and leaves no verdict.
        """

        tree = self._git("rev-parse", "HEAD^{tree}")
        clone_head = self._run(["git", "-C", str(clone), "rev-parse", "HEAD"])
        try:
            baseline_bytes = baseline.read_bytes()
        except OSError:
            return None
        tree_id, clone_id = tree.stdout.strip(), clone_head.stdout.strip()
        commit = self.release_commit
        if tree.returncode != 0 or clone_head.returncode != 0 or commit is None:
            return None
        if not (_is_commit_id(commit) and _is_commit_id(tree_id) and _is_commit_id(clone_id)):
            return None
        digest = hashlib.sha256(baseline_bytes + b"\0" + clone_id.encode("ascii")).hexdigest()
        return {"commit": commit, "tree": tree_id, "corpus_digest": digest}

    def _passed_verdict(self, path: Path, key: Mapping[str, str]) -> bool:
        """Whether ``path`` holds a passed verdict for this tree and corpus digest."""

        payload = self._read_json(path)
        return (
            isinstance(payload, dict)
            and payload.get("schema_id") == FIRST_CONTACT_VERDICT_SCHEMA_ID
            and payload.get("state") == "passed"
            and all(payload.get(name) == key[name] for name in ("tree", "corpus_digest"))
        )

    @staticmethod
    def _read_json(path: Path) -> Any:
        """The JSON object a command wrote to ``path``; None when it is absent or unreadable."""

        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None

    @staticmethod
    def _first_contact_problems(result: Any) -> list[str]:
        """What a replay's artifact names as wrong: its regressions, failed steps, cleanup error."""

        if not isinstance(result, dict):
            return []
        problems: list[str] = []
        replay = result.get("replay")
        regressions = replay.get("regressions") if isinstance(replay, dict) else None
        if regressions:
            problems.append("regressed: " + "; ".join(str(line) for line in regressions))
        steps = result.get("steps") if isinstance(result.get("steps"), list) else []
        failed = [
            f"{row.get('name')} ({row.get('reason')})"
            for row in steps
            if isinstance(row, dict) and row.get("state") == "fail"
        ]
        if failed:
            problems.append("failed step(s): " + ", ".join(failed))
        room = result.get("room") if isinstance(result.get("room"), dict) else {}
        if room.get("cleanup_error"):
            problems.append(f"room cleanup failed: {room['cleanup_error']}")
        return problems

    # -- the shared-store guard (aiworkhub.shared_store_guard) ---------------

    @staticmethod
    def _guard() -> ModuleType:
        """The guard module, in-process (_src_module); it is the one owner of what a
        store regression is, so this script restates none of it."""

        return _src_module("aiworkhub.shared_store_guard")

    def _step_store_snapshot(self) -> str:
        """Copy the four tracked stores and their sentinel before the cut changes anything.

        ``--dry-run`` copies nothing: it only checks the stores against the newest
        sentinel. A store that already lost rows since that sentinel fails the step, as
        a snapshot of it would make the loss the baseline.
        """

        guard = self._guard()
        if self.options.dry_run:
            done = guard.check(self.root)
            if done["regressions"]:
                raise StepFailed(self._regression_text(guard, done["regressions"], ()))
            return (
                f"dry run, nothing copied: the shared stores are {done['state']} "
                f"against snapshot {done['snapshot']}"
            )
        done = guard.snapshot(self.root)
        if done["state"] != "ok":
            # An intended drop (a purge, a retention run) is accepted by a snapshot that says so.
            accept = (
                "python -c \"from aiworkhub import shared_store_guard as g; "
                "g.snapshot('.', accept_regression=True)\""
            )
            raise StepFailed(
                "refusing to snapshot, the shared stores already regressed since the last "
                f"snapshot: {self._regression_text(guard, done['regressions'], ())}; "
                f"restore them with shared_store_guard.restore, or accept the drop with {accept}"
            )
        self.store_snapshot = done
        copied = sum(1 for store in done["stores"].values() if store["exists"])
        return (
            f"{copied} of {len(guard.SHARED_STORES)} shared stores copied to "
            f"{guard.SNAPSHOT_ROOT_PARTS[-1]}/{done['snapshot']} (floor {done['floor_source']})"
        )

    def _step_private_names(self) -> str:
        """No git-tracked .aiworkhub store, and nothing this release adds, may name a
        hosted project (NF-2026-02512, NF-2026-02823).

        aiworkhub.private_names owns the deny list, both scans and their failure text,
        which names store, table, column and row count, or path / commit sha and line
        number, never a listed name. The diff scan covers what the previous release tag
        (_last_release_tag) ..HEAD adds to tracked text files and its commit messages, so
        legacy lines never block; with no such tag the step fails, naming why. With no
        list there is nothing to check against, so the step is skipped, not ok.

        Before the list is read, and so without one, every commit since that tag is scanned
        for the live key shapes GitHub push protection refuses on form alone (KEY_SHAPES;
        the failure names kind, commit and path, never the text); --key-shapes-allowed
        skips only that scan.
        """

        since = self._last_release_tag()
        if since is not None and not self.options.key_shapes_allowed:
            added = self._git(
                "log",
                "-p",
                "-U0",
                "--no-ext-diff",
                "--no-textconv",
                f"--format={KEY_SHAPE_COMMIT_MARKER}%H",
                f"-G{KEY_SHAPE_ERE}",
                f"{since}..HEAD",
                timeout=LONG_GIT_TIMEOUT_SECONDS,
            )
            if added.returncode != 0:
                # Not _require: its last output line may be an added line holding the key.
                raise StepFailed(f"key_shape_scan_unavailable:git_exit_{added.returncode}")
            shaped = _key_shape_hits(added.stdout)
            if shaped:
                raise StepFailed(_key_shape_failure(shaped))
        names = _src_module("aiworkhub.private_names")
        try:
            deny = names.load(self.root)
        except names.PrivateNamesError as exc:
            raise StepFailed(str(exc)) from None
        if deny is None:
            raise StepSkipped(f"no private-name list at {names.LIST_RELATIVE}")
        listed = self._git("ls-files", "-z", "--", names.TRACKED_STORE_PATHSPEC)
        if listed.returncode != 0:
            raise StepFailed(
                f"{names.TRACKED_UNAVAILABLE_PREFIX}:git_exit_{listed.returncode}"
            )
        stores = names.parse_tracked_stores(listed.stdout)
        try:
            hits = names.scan(self.root, stores, deny)
        except names.PrivateNamesError as exc:
            raise StepFailed(str(exc)) from None
        failures = [names.scan_failure(hits)] if hits else []
        found: dict[str, Any] | None = None
        if since is None:
            failures.append(f"{names.DIFF_UNCHECKED_PREFIX}:no_previous_release_tag")
        else:
            try:
                found = names.scan_diff(self.root, since, deny)
            except names.PrivateNamesError as exc:
                failures.append(str(exc))
            else:
                if found["hits"]:
                    failures.append(names.diff_scan_failure(found["hits"]))
        if failures or found is None:
            raise StepFailed("; ".join(failures))
        return (
            f"{len(stores)} tracked stores, {found['added_lines']} added lines and "
            f"{found['commits']} commit messages since {found['since']} name none of the "
            f"{deny.count} listed names"
        )

    def _step_store_check(self) -> str:
        """After the receipt, before the push: no shared store may be behind this cut's snapshot.

        A store that lost rows is restored from the snapshot through the backup API,
        never by git, and the cut fails naming it with its before and after counts. A
        store that cannot be read is named and left as it is.
        """

        snapshot, regressed = self._check_and_restore(self._guard())
        if regressed is not None:
            raise StepFailed(regressed)
        return f"the shared stores are at or above snapshot {snapshot}"

    def _check_and_restore(self, guard: ModuleType) -> tuple[str, str | None]:
        """Check the shared stores against this cut's snapshot, restoring any that regressed.

        Returns the snapshot's name and None when no store is behind it, else that name
        and the line naming each regressed store with its counts and what restoring it
        did. Restores from this run's own snapshot directory (never git). Refuses, as
        StepFailed, when there is nothing to compare with.
        """

        taken = self.store_snapshot
        if taken is None:
            raise StepFailed("this cut took no store snapshot, so the stores cannot be checked")
        done = guard.check(self.root)
        if done["state"] == guard.STATE_NO_SAMPLE:
            raise StepFailed("the store snapshot's sentinel is gone, so the stores cannot be checked")
        if not done["regressions"]:
            return str(done["snapshot"]), None
        wanted = [item["path"] for item in done["regressions"] if item["restorable"]]
        restored = guard.restore(self.root, Path(taken["path"]), wanted) if wanted else []
        text = self._regression_text(guard, done["regressions"], restored)
        if not wanted:
            text += "; none of them is restorable, nothing was restored"
        return str(done["snapshot"]), text

    def _stores_after_failed_cut(self, failed: StepResult | None) -> str | None:
        """What the store check finds when the cut failed after its snapshot and before store_check.

        A failure at wsl_tests, first_contact_replay or the receipt leaves store_check not
        run, yet the stores can have gone backwards in that window (as on 2026-11-26): they
        are checked and restored here, and the line is None when none is behind. Never raises.
        """

        ran = any(r.name == "store_check" and r.status != "not_run" for r in self.results)
        if failed is None or self.store_snapshot is None or ran or self.options.dry_run:
            return None
        try:
            _, regressed = self._check_and_restore(self._guard())
        except Exception as exc:  # a recovery note must never replace the cut's own failure
            return f"the shared stores could not be checked: {_one_line(str(exc) or type(exc).__name__)}"
        return regressed

    @staticmethod
    def _regression_text(
        guard: ModuleType, regressions: Sequence[Mapping[str, Any]], restored: Sequence[Any]
    ) -> str:
        """One line per regressed store: its counts, and what restoring it did."""

        outcome = {item["path"]: item for item in restored}
        parts = []
        for regression in regressions:
            text = guard.describe(regression)
            attempt = outcome.get(regression["path"])
            if attempt is None:
                text += "; not restored" if restored else ""
            elif attempt["restored"]:
                text += f"; restored from {regression['snapshot']} ({attempt['after']['row_count']} rows)"
            else:
                text += f"; restore failed: {attempt.get('error')}"
            parts.append(text)
        return f"shared store regression: {' | '.join(parts)}"

    def _push_refs(self, args: Sequence[str], log_name: str) -> None:
        """``git push`` of ``args``, never forced; a refusal fails naming the remote's lines."""

        done = self._git(*args, timeout=LONG_GIT_TIMEOUT_SECONDS)
        if done.returncode != 0:
            # The remote's refusal runs over many lines; the last one names nothing.
            log = self._write_log(log_name, done)
            refusal = _push_refusal_lines(done.output)
            if refusal:
                raise StepFailed(
                    f"git push failed (exit {done.returncode}; whole output in {log}): "
                    + " | ".join(refusal)
                )
            self._require(done, "git push")

    def _step_push(self) -> str:
        """NF-2026-03197: main alone; its tag waits until ci-watch saw its CI green."""

        if not self.options.push:
            raise StepSkipped(
                "--push not given; publish in this order: "
                f"{shlex.join(['git', *self._push_args()])}; wait until the CI of "
                f"{self._release_commit_name()} is green; "
                f"{shlex.join(['git', *self._push_tag_args()])}"
            )
        # The push publishes whatever main names now, so an accept that landed since the
        # release commit is refused here, not only at the tag.
        self._refuse_moved_head(
            self.release_commit,
            since="the release commit",
            before="the push",
            outcome=f"{MAIN_BRANCH} not pushed",
        )
        self._push_refs(self._push_args(), "push")
        self.pushed_sha = self.release_commit if _is_commit_id(self.release_commit) else None
        return (
            f"{MAIN_BRANCH} pushed to {REMOTE} alone; {self.tag} waits for the CI of "
            f"{self._release_commit_name()}"
        )

    def _release_commit_name(self) -> str:
        """The release commit's short id, or what it is while no id is known."""

        commit = self.release_commit
        if commit is not None and _is_commit_id(commit):
            return commit[:12]
        return "the release commit"

    # -- continuation (NF-2026-03197) ----------------------------------------

    def _vsix_sha256(self) -> str:
        """The package file's sha256 as release_receipt.py digests it, its one definition."""

        return str(_load_sibling("release_receipt").sha256_file(self.root / self.vsix))

    def _write_continuation(self, record: Mapping[str, Any]) -> None:
        """Replace the continuation record whole: a reader sees the old record or the new."""

        self.scratch.mkdir(parents=True, exist_ok=True)
        path = self.scratch / CONTINUATION_RECORD
        partial = path.with_name(f"{path.name}.partial")
        text = json.dumps(record, sort_keys=True) + "\n"
        partial.write_text(text, encoding="utf-8", newline="")
        os.replace(partial, path)

    def _start_continuation(self) -> None:
        """Write the record a rerun continues from, just before the first tail step.

        It names the release commit, the package file's sha256 and the store snapshot, and
        each tail step once finished (_finish_tail_step). One that cannot be written is
        named and the cut goes on: a rerun then runs every step again.
        """

        try:
            if not _is_commit_id(self.release_commit):
                raise ValueError(f"the release commit {self.release_commit!r} is no commit id")
            taken = self.store_snapshot
            snapshot = (
                None
                if taken is None
                else {"path": str(taken["path"]), "snapshot": str(taken["snapshot"])}
            )
            record = {
                "schema_id": CONTINUATION_SCHEMA_ID,
                "version": self.version,
                "tag": self.tag,
                "push": self.options.push,
                "vsix": self.vsix,
                "release_commit": self.release_commit,
                "vsix_sha256": self._vsix_sha256(),
                "store_snapshot": snapshot,
                "finished": [],
            }
            self._write_continuation(record)
        except Exception as exc:  # the record only spares a rerun work; the cut goes on
            self._continuation_unwritten(exc)
            return
        self.continuation = record
        self.continuation_stored = True

    def _continuation_unwritten(self, exc: BaseException) -> None:
        """Name a record that could not be written, and leave none that could mislead."""

        path = self.scratch / CONTINUATION_RECORD
        with contextlib.suppress(OSError):
            path.unlink(missing_ok=True)
        self.continuation = None
        self.continuation_stored = False
        reason = _one_line(str(exc) or type(exc).__name__)
        self._emit(
            "note",
            "continuation",
            f"{self._relative(path)} not written ({reason}), so a rerun of the same command "
            "runs every step again",
        )

    def _finish_tail_step(self, name: str) -> None:
        """Add the finished tail step ``name`` to the record: a rerun continues after it."""

        self.tail_done.add(name)
        if self.continuation is None or not self.continuation_stored:
            return
        finished = [step for step in TAIL_STEPS if step in self.tail_done]
        record = {**self.continuation, "finished": finished}
        try:
            self._write_continuation(record)
        except OSError as exc:
            self._continuation_unwritten(exc)
            return
        self.continuation = record

    def _drop_continuation(self) -> None:
        """A finished cut leaves no record; one that cannot be removed is named."""

        path = self.scratch / CONTINUATION_RECORD
        try:
            path.unlink(missing_ok=True)
        except OSError as exc:
            reason = _one_line(str(exc) or type(exc).__name__)
            self._emit("note", "continuation", f"{self._relative(path)} not removed ({reason})")
        self.continuation = None
        self.continuation_stored = False

    def _continuation(self) -> str | None:
        """The tail step a rerun of the same command continues at; None runs every step.

        Read from this version's record (_start_continuation), and only while HEAD is its
        release commit, the package file has its sha256 and the tag, when there is one, names
        that commit. Any other state, an unreadable record included, runs the ordinary steps,
        which decide as for any cut. A dry run never continues.
        """

        if self.options.dry_run or release_metadata.VALID_VERSION.fullmatch(self.version) is None:
            return None
        path = self.scratch / CONTINUATION_RECORD
        try:
            if not path.is_file() or path.stat().st_size > MAX_CONTINUATION_RECORD_BYTES:
                return None
            record = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        pending = self._pending_tail_step(record)
        if pending is None:
            return None
        commit = record["release_commit"]
        try:
            if self._read_head() != commit or self._vsix_sha256() != record["vsix_sha256"]:
                return None
            if self._tag_target() not in (None, commit):
                return None
            taken = record["store_snapshot"]
            if taken is not None:
                # store_check restores from this directory: only one the guard keeps counts.
                kept = self._guard().snapshot_root(self.root).resolve()
                if Path(taken["path"]).resolve().parent != kept:
                    return None
        except Exception:  # an unknown answer never continues: the ordinary steps decide
            return None
        self.release_commit = commit
        self.current = self.version
        self.store_snapshot = record["store_snapshot"]
        self.tail_done = set(record["finished"])
        if self.options.push and "push" in self.tail_done:
            self.pushed_sha = commit
        self.continuation = record
        self.continuation_stored = True
        return pending

    def _pending_tail_step(self, record: object) -> str | None:
        """The first unfinished tail step of a well-formed record of this cut, else None."""

        if not isinstance(record, dict):
            return None
        finished = record.get("finished")
        taken = record.get("store_snapshot")
        snapshot_ok = taken is None or (
            isinstance(taken, dict) and isinstance(taken.get("path"), str)
        )
        if (
            record.get("schema_id") != CONTINUATION_SCHEMA_ID
            or record.get("version") != self.version
            or record.get("tag") != self.tag
            or record.get("push") is not self.options.push
            or record.get("vsix") != self.vsix
            or not _is_commit_id(record.get("release_commit"))
            or not isinstance(record.get("vsix_sha256"), str)
            or not isinstance(finished, list)
            or len(finished) >= len(TAIL_STEPS)
            or finished != list(TAIL_STEPS[: len(finished)])
            or not snapshot_ok
        ):
            return None
        return TAIL_STEPS[len(finished)]

    def _release_state(self) -> tuple[str, str]:
        """(state, detail) of the GitHub Release of the tag: one read of ``gh release view``."""

        argv = ["gh", "release", "view", self.tag, "--json", "isDraft", "--jq", ".isDraft"]
        try:
            done = self._run(argv, timeout=CI_WATCH_GH_TIMEOUT_SECONDS)
        except FileNotFoundError:
            return "unavailable", "gh_not_found"
        except (OSError, subprocess.SubprocessError) as exc:
            return "unavailable", f"gh_{type(exc).__name__}"
        if done.returncode == 0:
            answer = done.stdout.strip().lower()
            if answer == "false":
                return "published", ""
            if answer == "true":
                return "draft", ""
            return "unavailable", f"gh release view answered {answer[:40]!r}"
        if "release not found" in done.output.lower():
            return "missing", ""
        return "unavailable", f"gh release view failed: {_last_line(done.output)}"

    def _ci_watcher(self) -> ModuleType:
        """scripts/release_ci_watch.py; one that cannot be loaded fails the step, never skips."""

        try:
            return _load_sibling("release_ci_watch")
        except (ImportError, OSError, SyntaxError) as exc:
            raise StepFailed(
                f"scripts/release_ci_watch.py cannot be loaded ({_one_line(str(exc))}), so "
                "nothing is read and nothing counts as green"
            ) from exc

    def _step_ci_watch(self) -> str:
        """Follow the CI of the pushed release commit until it settles; read-only.

        NF-2026-03197: the tag waits for this step, so only green is ok. A red run, the
        bound reached unsettled, an unavailable state or one outside the recipe's vocabulary
        fails it, and no tag is made. Starts no push, tag, release or rerun: the recipe's
        reads only; the GitHub Release is release-watch's.
        """

        if not self.options.push:
            raise StepSkipped(
                f"--push not given; nothing was pushed, so no CI of {self.tag} to watch"
            )
        minutes = self.options.ci_watch_minutes
        if minutes <= 0:
            raise StepFailed(
                f"--ci-watch-minutes {minutes:g} reads no CI, so {self.tag} is not made"
            )
        sha = self.pushed_sha
        if sha is None or not _is_commit_id(sha):
            raise StepFailed(
                "no id of the pushed release commit is known, so its CI cannot be named"
            )
        watcher = self._ci_watcher()
        collector = self.host.ci_collector
        if collector is None:
            try:
                recipe = _src_module("aiworkhub.recipes.ci_failures")
            except Exception as exc:  # src/ missing or half-importable: never a green CI
                raise StepFailed(
                    "aiworkhub.recipes.ci_failures cannot be imported "
                    f"({type(exc).__name__}: {_one_line(str(exc))}), so no CI is read"
                ) from exc

            def collector(ref: str) -> dict[str, Any]:
                return recipe.collect(self.root, ref, CI_WATCH_MAX_LINES)

        result = watcher.follow(
            collector,
            None,
            ref=sha,
            bound_seconds=minutes * 60.0,
            poll_seconds=CI_WATCH_POLL_SECONDS,
            clock=self.host.clock,
            sleep=self.host.sleep,
            progress=lambda line: self._emit("wait", CI_WATCH_STEP, line),
        )
        verdict, short = result["verdict"], sha[:12]
        if verdict == "green":
            runs = ", ".join(f"{run['workflow']} {run['conclusion']}" for run in result["runs"])
            return (
                f"CI green for {short} ({runs}); {result['polls']} poll(s); "
                f"{self.tag} is made next"
            )
        if verdict == "red":
            self.ci_red = True
            self.ci_rerun_advice = watcher.rerun_advice(watcher.rerun_commands(result))
            log = self._write_log(CI_WATCH_STEP, Completed(1, watcher.red_report(result)))
            raise StepFailed(
                f"CI red for {short} ({self.tag}); no tag was made, so {self.version} stays "
                f"free; whole excerpts in {log}; {watcher.red_headline(result)}"
                + (f"; {self.ci_rerun_advice}" if self.ci_rerun_advice else "")
            )
        if verdict == "unsettled":
            raise StepFailed(
                f"unsettled: CI of {short} ({self.tag}) is not settled after {minutes:g} min "
                f"({result['polls']} polls; last: {result['last']}); not green, so {self.tag} "
                f"is not made; rerun the same command to continue at {CI_WATCH_STEP}"
            )
        if verdict == "unavailable":
            raise StepFailed(
                f"CI state of {short} unavailable ({result['reason']}); not green, so "
                f"{self.tag} is not made"
            )
        raise StepFailed(
            f"CI state {result.get('reason')} of {short} is not green, red, pending or "
            f"no_runs; never read as green, so {self.tag} is not made"
        )

    def _step_push_tag(self) -> str:
        """NF-2026-03197: the tag alone, once ci-watch saw the CI of the commit it names green."""

        if not self.options.push:
            raise StepSkipped(
                f"--push not given; once the CI of {self._release_commit_name()} is green: "
                f"{shlex.join(['git', *self._push_tag_args()])}"
            )
        self._push_refs(self._push_tag_args(), PUSH_TAG_STEP)
        return f"{self.tag} pushed to {REMOTE} alone"

    def _step_release_watch(self) -> str:
        """Follow the GitHub Release of the pushed tag until it exists and is not a draft.

        NF-2026-03197: what ci-watch asked for before, with its bound and polling; reads
        only. Still missing or a draft at the bound is unsettled, an unreadable state is
        unavailable: either fails the step, and a rerun of the same command continues here.
        """

        if not self.options.push:
            raise StepSkipped(f"--push not given; no GitHub Release of {self.tag} to watch")
        minutes = self.options.ci_watch_minutes
        watcher = self._ci_watcher()
        result = watcher.follow_release(
            self._release_state,
            bound_seconds=minutes * 60.0,
            poll_seconds=CI_WATCH_POLL_SECONDS,
            clock=self.host.clock,
            sleep=self.host.sleep,
            progress=lambda line: self._emit("wait", RELEASE_WATCH_STEP, line),
        )
        again = f"rerun the same command to continue at {RELEASE_WATCH_STEP}"
        if result["verdict"] == "unsettled":
            raise StepFailed(
                f"unsettled: GitHub Release {self.tag} is not published after {minutes:g} min "
                f"({result['polls']} polls; last: {result['last']}); {again}"
            )
        if result["verdict"] != watcher.RELEASE_PUBLISHED:
            raise StepFailed(
                f"GitHub Release {self.tag} unavailable ({result.get('reason')}); {again}"
            )
        return f"GitHub Release {self.tag} published; {result['polls']} poll(s)"


def _wsl_python_option(value: str) -> str:
    """The --wsl-python value: ``python3`` or an absolute POSIX path, else a named refusal.

    The interpreter runs inside WSL, so a relative path, a Windows path and a
    path with whitespace or a backslash cannot name it, and ``env``, which starts
    the suite, would read a path containing ``=`` as a NAME=VALUE assignment.
    """

    if value == WSL_PYTHON:
        return value
    if not value.startswith("/"):
        cause = "it does not start with '/'"
    elif "\\" in value:
        cause = "it contains a backslash"
    elif any(char.isspace() for char in value):
        cause = "it contains whitespace"
    elif "=" in value:
        cause = "it contains '=' (env would read it as an assignment)"
    else:
        return value
    raise argparse.ArgumentTypeError(
        f"{value!r} is not {WSL_PYTHON} or an absolute POSIX path: {cause}"
    )


def _ci_watch_minutes_option(value: str) -> float:
    """The --ci-watch-minutes value: a finite number of minutes, 0 or more, else a named refusal."""

    try:
        minutes = float(value)
    except ValueError:
        minutes = math.nan
    if not (math.isfinite(minutes) and minutes >= 0):
        raise argparse.ArgumentTypeError(f"{value!r} is not a finite number of minutes >= 0")
    return minutes


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="release_cut.py",
        description="Cut one AIWorkHub release in order; stop at the first failing step.",
    )
    parser.add_argument("version", help="the release version, MAJOR.MINOR.PATCH")
    parser.add_argument(
        "--dry-run", action="store_true", help="print the plan and run only the read-only checks"
    )
    parser.add_argument(
        "--push",
        action="store_true",
        help="push main, wait until its CI is green, then tag and push the tag; never forced",
    )
    parser.add_argument("--skip-wsl", action="store_true", help="do not run the WSL suite")
    parser.add_argument(
        "--skip-first-contact",
        action="store_true",
        help="do not replay the tracked first-contact baselines",
    )
    parser.add_argument(
        "--full-suite",
        action="store_true",
        help="run the whole suite on the host and in WSL, never the test-impact selection",
    )
    parser.add_argument(
        "--wsl-baseline",
        type=Path,
        default=WSL_BASELINE if WSL_BASELINE.is_file() else None,
        metavar="PATH",
        help=f"known WSL failures, one pytest node id per line (default: {WSL_BASELINE.name}, tracked)",
    )
    parser.add_argument(
        "--wsl-python",
        type=_wsl_python_option,
        default=WSL_PYTHON,
        metavar="PATH",
        help=(
            f"the WSL interpreter that has pytest, xdist and pytest-timeout: {WSL_PYTHON} "
            "(default) or an absolute POSIX path such as /root/venv/bin/python; Git Bash "
            "rewrites a leading '/' unless MSYS_NO_PATHCONV=1 is set"
        ),
    )
    parser.add_argument(
        "--key-shapes-allowed",
        action="store_true",
        help=(
            "skip the scan of the release's commits for key-shaped strings (GitHub push "
            "protection); the private-name check stays"
        ),
    )
    parser.add_argument(
        "--allow-dirty",
        action="extend",
        nargs="+",
        default=[],
        metavar="PATH",
        help="paths that may be dirty; they stay out of the release commit",
    )
    parser.add_argument(
        "--ci-watch-minutes",
        type=_ci_watch_minutes_option,
        default=CI_WATCH_DEFAULT_MINUTES,
        metavar="MINUTES",
        help=(
            "with --push: how long ci-watch polls the CI of the pushed release commit, and "
            "release-watch the GitHub Release of the tag, before each reports 'unsettled' "
            f"(default {CI_WATCH_DEFAULT_MINUTES:g}); with --push it must be above 0"
        ),
    )
    return parser


def main(argv: Sequence[str] | None = None, *, host: Host | None = None) -> int:
    args = _parser().parse_args(None if argv is None else list(argv))
    options = Options(
        version=args.version,
        dry_run=args.dry_run,
        push=args.push,
        skip_wsl=args.skip_wsl,
        skip_first_contact=args.skip_first_contact,
        wsl_baseline=args.wsl_baseline,
        wsl_python=args.wsl_python,
        allow_dirty=tuple(args.allow_dirty),
        full_suite=args.full_suite,
        key_shapes_allowed=args.key_shapes_allowed,
        ci_watch_minutes=args.ci_watch_minutes,
    )
    if host is None:
        _bind_children_to_this_process()
        host = Host.current()
    return ReleaseCut(options, host).run()


if __name__ == "__main__":
    if isinstance(sys.stdout, io.TextIOWrapper):
        sys.stdout.reconfigure(errors="replace")
    sys.exit(main())
