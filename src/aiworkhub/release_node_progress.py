"""Each node's start and outcome in one release suite run, streamed to disk (NF-2026-01131).

Opt in with ``python -m pytest -p aiworkhub.release_node_progress
--release-node-progress=PATH``. scripts/release_cut.py loads it in every suite run, on the
host and in WSL: a whole-suite run with PATH ``.scratch/release/VERSION/STEP_progress.jsonl``,
any other run with an in-flight record of its own beside it, which only a stall reads. The
cut's resume record was written only once pytest had exited, so the 0.13.25 cut, killed by
an editor reload mid-suite, left nothing behind and its rerun started the ~29.6k-node suite
over.

The record is JSON lines. The cut writes the first before the run (``write_header``): the
run's inputs and their digest, with under ``inputs["passed"]`` the node ids an earlier run
recorded as passed that this run carries instead of running them again. The plugin then
appends one line once the run collected, one as each node starts and one as it finishes:

* ``{"event": "collected", "count": N}``, once: how many nodes the run collected, the
  carried ones deselected (NF-2026-01147). Under ``-n 0`` from ``pytest_collection_finish``;
  under xdist, whose controller collects nothing, from the first
  ``pytest_xdist_node_collection_finished``, every worker collecting the same nodes. A node
  of those no other line names never started: what xdist had not handed out when a crashed
  worker ended the run leaves no line of its own;
* ``{"event": "start", "nodeid": ID}`` from ``pytest_runtest_logstart``;
* ``{"event": "finish", "nodeid": ID, "outcome": O, "when": W}`` from the node's last
  ``pytest_runtest_logreport``: its teardown, or the report xdist makes up for a node whose
  worker crashed (``when`` ``???``). O is ``failed`` when a phase failed, else ``skipped``
  when one skipped, else ``passed``; W is the phase that decided it.

Only the process that reports writes: the xdist controller, or the one process under
``-n 0``. A worker's hooks write nothing, so no two processes append to the file. Each line
is one unbuffered write of the line and its newline, handed to the OS before the next
report is read: a kill (the stall guard ending the tree, an editor reload ending the cut)
loses at most the line being written, and ``read_record`` parses every complete line and
leaves out a last one without its newline. Nothing is fsynced, so a lost machine may lose
lines a killed process keeps.

Where the run collects (each xdist worker, or the one process) the plugin deselects the
nodes the header carries as passed. It reads them from the first line alone, which the cut
wrote before the run and nothing rewrites during it, so a worker xdist starts late collects
what the others did. A header that cannot be read carries nothing, and the run runs all it
selected. A write that fails ends the record, which the terminal summary names, and never
fails the run: whatever the record lacks runs again.

Where a process collects for longer than STACK_SECONDS (half the stall budget) it dumps its
Python stacks into a file beside the record (``stack_path``), which the stall line names. The
timer that dumps them is cancelled once collection ends, so no test runs with it armed.
"""

from __future__ import annotations

import contextlib
import faulthandler
import json
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping, Sequence

import pytest

from .platform_io import atomic_replace

SCHEMA_ID = "aiworkhub.release_node_progress.v1"
# The option naming the record. scripts/release_cut.py builds it into every suite run as
# NODE_PROGRESS_OPTION, whose identity with this one
# tests/test_release_cut_node_progress_resume_nf01131.py asserts.
OPTION = "--release-node-progress"
_DEST = "release_node_progress"
_PLUGIN_NAME = "aiworkhub_release_node_progress"
# A whole ~29.6k-node run writes ~7 MB and a header carrying every node id ~3 MB; a record
# past this bound is never read, so it carries nothing.
MAX_RECORD_BYTES = 64 * 1024 * 1024
START = "start"
FINISH = "finish"
COLLECTED = "collected"
# By rank: a node's outcome is the highest one of its phases reported.
OUTCOMES: tuple[str, ...] = ("passed", "skipped", "failed")
_RANK = {outcome: rank for rank, outcome in enumerate(OUTCOMES)}
# After these phases a node has another report coming; any other phase is its last.
_EARLY_PHASES = frozenset({"setup", "call"})
_HEADER_KEYS = frozenset({"schema_id", "inputs", "inputs_digest"})
_START_KEYS = frozenset({"event", "nodeid"})
_FINISH_KEYS = frozenset({"event", "nodeid", "outcome", "when"})
_COLLECTED_KEYS = frozenset({"event", "count"})
# NF-2026-03413: half of release_cut's STALL_BUDGET_SECONDS (1200 s), after which the stall guard
# ends a silent run. A process still collecting after this long dumps its stacks beside the record
# (CollectionStacks). A test sets it on this module; it is not an option.
STACK_SECONDS = 600.0
STACK_SUFFIX = ".stacks.txt"


@dataclass(frozen=True)
class Record:
    """A progress record read whole: its header, the last line of each node and how many nodes
    its run collected."""

    inputs: dict[str, Any]
    inputs_digest: str
    # (outcome, when) of each node whose last line is a finish line.
    outcomes: dict[str, tuple[str, str]]
    # Each node whose last line is a start line, in the order they started.
    in_flight: tuple[str, ...]
    # The count of the collected line; None without one, when how many nodes of the run
    # never started is unknown.
    collected: int | None = None

    @property
    def carried(self) -> tuple[str, ...]:
        """The passed node ids the header carried from an earlier run."""

        return tuple(self.inputs["passed"])

    @property
    def excluded(self) -> tuple[str, ...]:
        """The node ids the header left out of the run by exact id (NF-2026-03403): owed to a
        serial rerun, so never passed and never carried."""

        return tuple(self.inputs.get("excluded", ()))

    @property
    def passed(self) -> frozenset[str]:
        """Every node the record holds as passed: carried and not run again, or finished so."""

        ran = {*self.outcomes, *self.in_flight, *self.excluded}
        carried = [node for node in self.carried if node not in ran]
        finished = [node for node, (outcome, _) in self.outcomes.items() if outcome == "passed"]
        return frozenset([*carried, *finished])


def _line(payload: Mapping[str, Any]) -> bytes:
    """One record line: canonical JSON in ASCII, so no value can hold a newline."""

    return (json.dumps(payload, sort_keys=True, separators=(",", ":")) + "\n").encode("ascii")


def _object(line: bytes) -> tuple[dict[str, Any] | None, str]:
    try:
        value = json.loads(line)
    except (ValueError, RecursionError):  # RecursionError: nested past json's depth
        return None, "invalid_json"
    if not isinstance(value, dict):
        return None, "not_an_object"
    return value, ""


def _header(line: bytes) -> tuple[dict[str, Any] | None, str]:
    """The header line as written (``write_header``), else ``(None, why)``."""

    value, why = _object(line)
    if value is None:
        return None, why
    if set(value) != _HEADER_KEYS or value["schema_id"] != SCHEMA_ID:
        return None, "header_schema_mismatch"
    inputs = value["inputs"]
    passed = inputs.get("passed") if isinstance(inputs, dict) else None
    if not isinstance(value["inputs_digest"], str) or not isinstance(passed, list):
        return None, "header_schema_mismatch"
    # ``excluded`` is optional; when present it is a list of node ids like ``passed``.
    excluded = inputs.get("excluded", [])
    if not isinstance(excluded, list):
        return None, "header_schema_mismatch"
    if not all(isinstance(node, str) and node for node in [*passed, *excluded]):
        return None, "header_schema_mismatch"
    return value, ""


def _event(line: bytes) -> tuple[tuple[Any, ...] | None, str]:
    """A body line as ``(COLLECTED, count)``, ``(START, node)`` or
    ``(FINISH, node, outcome, when)``, else ``(None, why)``."""

    value, why = _object(line)
    if value is None:
        return None, why
    event = value.get("event")
    if event == COLLECTED:
        count = value.get("count")
        # type(), never isinstance(): True is an int, and no count.
        if set(value) == _COLLECTED_KEYS and type(count) is int and count >= 0:
            return (COLLECTED, count), ""
        return None, "event_schema_mismatch"
    node = value.get("nodeid")
    if not isinstance(node, str) or not node:
        return None, "event_schema_mismatch"
    if event == START and set(value) == _START_KEYS:
        return (START, node), ""
    outcome, when = value.get("outcome"), value.get("when")
    if (
        event == FINISH
        and set(value) == _FINISH_KEYS
        and isinstance(outcome, str)
        and outcome in _RANK
        and isinstance(when, str)
        and when
    ):
        return (FINISH, node, outcome, when), ""
    return None, "event_schema_mismatch"


def read_record(path: Path) -> tuple[Record | None, str]:
    """The record at ``path`` read whole, else ``(None, why)``; ``(None, "")`` when there is none.

    Every complete line must be one this module writes, the first a header, or the record
    is unusable (``record_unreadable:line_N:WHY``) and never read in part. So is one with a
    second collected line: the plugin writes one, and two leave the run's count unknown. A
    last line without its newline is one a kill cut short, and is left out.
    """

    try:
        with path.open("rb") as handle:
            raw = handle.read(MAX_RECORD_BYTES + 1)
    except FileNotFoundError:
        return None, ""
    except OSError as exc:
        return None, f"record_unreadable:{type(exc).__name__}"
    if len(raw) > MAX_RECORD_BYTES:
        return None, f"record_over_{MAX_RECORD_BYTES}_bytes"
    # Whatever follows the last newline is a line a kill cut short, or nothing.
    lines = raw.split(b"\n")[:-1]
    if not lines:
        return None, "record_unreadable:no_header"
    header, why = _header(lines[0])
    if header is None:
        return None, f"record_unreadable:line_1:{why}"
    last: dict[str, tuple[Any, ...]] = {}
    collected: int | None = None
    for number, line in enumerate(lines[1:], start=2):
        event, why = _event(line)
        if event is None:
            return None, f"record_unreadable:line_{number}:{why}"
        if event[0] == COLLECTED:
            if collected is not None:
                return None, f"record_unreadable:line_{number}:collected_repeated"
            collected = event[1]
            continue
        # Moved to the end, so the order is that of each node's last line.
        last.pop(event[1], None)
        last[event[1]] = event
    outcomes = {node: (event[2], event[3]) for node, event in last.items() if event[0] == FINISH}
    in_flight = tuple(node for node, event in last.items() if event[0] == START)
    inputs, digest = dict(header["inputs"]), header["inputs_digest"]
    return Record(inputs, digest, outcomes, in_flight, collected), ""


def _first_header(path: Path) -> dict[str, Any] | None:
    """The header at ``path`` read from its first line alone; None when it cannot be."""

    try:
        with path.open("rb") as handle:
            first = handle.readline(MAX_RECORD_BYTES + 1)
    except OSError:
        return None
    if not first.endswith(b"\n"):
        return None
    return _header(first[:-1])[0]


def carried_passed(path: Path) -> frozenset[str]:
    """The node ids the header at ``path`` carries as passed; none when it cannot be read."""

    header = _first_header(path)
    return frozenset(header["inputs"]["passed"]) if header is not None else frozenset()


def skipped_nodes(path: Path) -> frozenset[str]:
    """Every node id the run must not collect: the header's passed ones it carries and the
    ones it excludes by exact id (``inputs["excluded"]``, NF-2026-03403); none when the
    header cannot be read.

    Exact ids only, as ``pytest --deselect`` matches by prefix: a node whose id merely starts
    with an excluded one still runs.
    """

    header = _first_header(path)
    if header is None:
        return frozenset()
    inputs = header["inputs"]
    return frozenset([*inputs["passed"], *inputs.get("excluded", ())])


def write_header(path: Path, inputs: Mapping[str, Any], digest: str) -> None:
    """Start the record at ``path`` with its header alone, replacing it atomically.

    ``inputs["passed"]`` lists the node ids the run carries as passed. Raises ValueError for
    a header ``read_record`` would refuse, and OSError when the record cannot be written,
    once the partial file is removed.
    """

    line = _line({"schema_id": SCHEMA_ID, "inputs": dict(inputs), "inputs_digest": digest})
    if _header(line[:-1])[0] is None:
        raise ValueError("a progress header needs a digest and inputs['passed'], node ids")
    partial = path.with_name(f"{path.name}.partial")
    try:
        partial.write_bytes(line)
        atomic_replace(partial, path)
    except OSError:
        with contextlib.suppress(OSError):
            partial.unlink(missing_ok=True)
        raise


def _decided(earlier: tuple[str, str] | None, outcome: str, when: str) -> tuple[str, str]:
    """A node's outcome and deciding phase after one more report.

    The highest-ranked outcome stands with the first phase that reported it, but a passed
    node is named by its call.
    """

    if earlier is None or _RANK[outcome] > _RANK[earlier[0]]:
        return outcome, when
    if outcome == earlier[0] == "passed" and when == "call":
        return outcome, when
    return earlier


class NodeProgress:
    """One run's record: deselects what the header carries, appends how many nodes the run
    collected, then each start and finish.

    ``reports`` marks the process whose hooks see every node's reports, the xdist controller
    or the one process under ``-n 0``: the record's only writer. Its hooks are the plugin's;
    tests drive them as pytest does.
    """

    def __init__(self, path: Path, *, reports: bool) -> None:
        self.path = path
        self.reports = reports
        self.stopped = ""
        self._counted = False
        self._phases: dict[str, tuple[str, str]] = {}
        self._file: Any = None

    def pytest_collection_modifyitems(self, config: Any, items: list[Any]) -> None:
        carried = skipped_nodes(self.path)
        dropped = [item for item in items if item.nodeid in carried]
        if dropped:
            config.hook.pytest_deselected(items=dropped)
            items[:] = [item for item in items if item.nodeid not in carried]

    def pytest_collection_finish(self, session: Any) -> None:
        # Under -n 0 the one process collected, the carried nodes deselected above. An xdist
        # controller collects nothing, so this never runs there.
        self._count(len(session.items))

    @pytest.hookimpl(optionalhook=True)
    def pytest_xdist_node_collection_finished(self, node: Any, ids: Sequence[str]) -> None:
        # Under xdist, on the controller: what one worker collected, its carried nodes
        # deselected. Optional, so a run without xdist loaded accepts the plugin.
        self._count(len(ids))

    def pytest_runtest_logstart(self, nodeid: str) -> None:
        if self.reports:
            self._append({"event": START, "nodeid": nodeid})

    def pytest_runtest_logreport(self, report: Any) -> None:
        outcome, when = report.outcome, str(report.when)
        # Another plugin's interim outcome (a rerun's) is no verdict; its last report is.
        if not self.reports or outcome not in _RANK:
            return
        node = report.nodeid
        decided = _decided(self._phases.pop(node, None), outcome, when)
        if when in _EARLY_PHASES:
            self._phases[node] = decided
            return
        self._append({"event": FINISH, "nodeid": node, "outcome": decided[0], "when": decided[1]})

    def pytest_terminal_summary(self, terminalreporter: Any) -> None:
        if self.stopped:
            terminalreporter.write_line(
                f"release node progress: stopped appending to {self.path}: {self.stopped}"
            )

    def _count(self, count: int) -> None:
        # Once: xdist hands out no node before every worker collected the same ids, so the
        # first worker's count is the run's.
        if self.reports and not self._counted:
            self._counted = True
            self._append({"event": COLLECTED, "count": count})

    def _append(self, payload: Mapping[str, Any]) -> None:
        if self.stopped:
            return
        view = memoryview(_line(payload))
        try:
            if self._file is None:
                # Unbuffered: each write below reaches the OS before the next report.
                self._file = open(self.path, "ab", buffering=0)
            while view:
                written = self._file.write(view)
                if not written:
                    raise OSError(f"wrote nothing of {len(view)} byte(s)")
                view = view[written:]
        except OSError as exc:
            self.stopped = f"{type(exc).__name__}: {exc.strerror or exc}"
            self.close()

    def close(self) -> None:
        if self._file is not None:
            with contextlib.suppress(OSError):
                self._file.close()
            self._file = None


def pytest_addoption(parser: Any) -> None:
    parser.getgroup("aiworkhub").addoption(
        OPTION,
        dest=_DEST,
        default=None,
        metavar="PATH",
        help=(
            "append each node's start and outcome to the release progress record PATH and "
            "deselect the nodes its header carries as passed (scripts/release_cut.py)"
        ),
    )


def pytest_configure(config: Any) -> None:
    path = config.getoption(_DEST)
    if path:
        progress = NodeProgress(Path(path), reports=not hasattr(config, "workerinput"))
        config.pluginmanager.register(progress, _PLUGIN_NAME)
        config.add_cleanup(progress.close)
        if progress.reports:
            # NF-2026-03413: before any worker collects, the stacks an earlier run left go.
            remove_stacks(progress.path)


@pytest.hookimpl(hookwrapper=True)
def pytest_collection(session: Any) -> Any:
    """Bound this process's collection (NF-2026-03413).

    A process still collecting after STACK_SECONDS dumps its stacks beside the record. The
    timer is cancelled whenever collection ends, however it ends, so no test runs with it
    armed: pytest's faulthandler plugin uses the same single timer.
    """

    watch = _collection_watch(session.config)
    if watch is None:
        yield
        return
    watch.start()
    try:
        yield
    finally:
        watch.stop()


def _collection_watch(config: Any) -> CollectionStacks | None:
    """This process's stack watch; None without a record, and in the xdist controller, which
    collects nothing."""

    progress = config.pluginmanager.get_plugin(_PLUGIN_NAME)
    if not isinstance(progress, NodeProgress):
        return None
    if progress.reports and config.pluginmanager.hasplugin("dsession"):
        return None
    workerinput = getattr(config, "workerinput", None)
    who = "main" if workerinput is None else str(workerinput["workerid"])
    return CollectionStacks(progress.path, who, STACK_SECONDS)


def stack_path(record: Path, who: str) -> Path:
    """The stack file of the process ``who`` (``main`` or an xdist worker id) beside ``record``."""

    return record.with_name(f"{record.name}.{who}{STACK_SUFFIX}")


def _stack_names(record: Path) -> list[str]:
    """The names of the stack files beside ``record``, of any size; none when they cannot be listed."""

    prefix = f"{record.name}."
    try:
        with os.scandir(record.parent) as entries:
            return [
                entry.name
                for entry in entries
                if entry.name.startswith(prefix)
                and entry.name.endswith(STACK_SUFFIX)
                and entry.is_file(follow_symlinks=False)
            ]
    except OSError:
        return []


def stack_files(record: Path) -> list[str]:
    """The names of the non-empty stack files beside ``record``, sorted."""

    named = []
    for name in _stack_names(record):
        with contextlib.suppress(OSError):
            if (record.parent / name).stat().st_size > 0:
                named.append(name)
    return sorted(named)


def remove_stacks(record: Path) -> None:
    """Remove the stack files an earlier run of ``record`` left; one that cannot be removed
    stays, and nothing raises."""

    for name in _stack_names(record):
        with contextlib.suppress(OSError):
            (record.parent / name).unlink()


class CollectionStacks:
    """One process's stack file and the faulthandler timer that dumps into it (NF-2026-03413).

    ``start`` opens the file and arms the timer; a file that cannot be opened arms nothing and
    never fails the run. ``stop`` cancels the timer, closes the file and removes it when no
    stack was dumped into it.
    """

    def __init__(self, record: Path, who: str, seconds: float) -> None:
        self.path = stack_path(record, who)
        self.seconds = seconds
        self._file: Any = None

    def start(self) -> None:
        try:
            self._file = self.path.open("wb")
        except OSError:
            self._file = None
            return
        try:
            faulthandler.dump_traceback_later(self.seconds, repeat=False, file=self._file)
        except (OSError, RuntimeError, ValueError):
            self.stop()

    def stop(self) -> None:
        if self._file is None:
            return
        faulthandler.cancel_dump_traceback_later()
        handle, self._file = self._file, None
        with contextlib.suppress(OSError):
            handle.close()
        with contextlib.suppress(OSError):
            if self.path.stat().st_size == 0:
                self.path.unlink()
