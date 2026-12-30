"""NF-2026-01131: a stalled or killed release suite resumes from the nodes it had not finished.

The NF-2026-00976 resume record keeps only failed node ids and is written only once pytest
exits, so the 0.13.25 cut, killed by an editor reload mid-suite, restarted the ~29.6k-node
suite from zero (35-57 min on the host, ~26 min in WSL). Every suite run now loads
aiworkhub.release_node_progress, which appends each node's start and outcome from the
reporting process as the run goes: the whole-suite run to
.scratch/release/VERSION/STEP_progress.jsonl, any other run (a narrowed or a resumed one, each
serial rerun) to an in-flight record of its own, so none of them touches that record. A
rerun whose record matches its inputs skips what the record holds as passed, unless a change
since the record's commit selects it; a record that cannot be read whole or does not match
skips nothing. A stall of any run names the nodes its record holds as started and not
finished.

The plugin's tests run a real pytest in a subprocess with an ini of its own and plugin
autoload off, so no installed plugin reorders or adds a test. The cut's tests drive
scripts/release_cut.py through a fake runner, as tests/test_release_cut_incremental_nf00976.py
does: no npm, WSL or git runs, the selector is injected and HEAD is SINCE. Where they prove
what a rerun runs, a real ``pytest --collect-only`` with the plugin reads the record the cut
wrote. Only those tests load the script (the ``loaded`` fixture).
"""

from __future__ import annotations

import importlib.util
import json
import os
import shlex
import subprocess
import sys
from pathlib import Path, PurePosixPath
from types import ModuleType, SimpleNamespace
from typing import Any, Callable, Sequence

import pytest

import aiworkhub.release_node_progress as progress

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "release_cut.py"
SRC = ROOT / "src"

CURRENT = "0.12.99"
VERSION = "0.13.0"
LINUX_ROOT = "/mnt/z/repo"
IMPACT_BASE = "v0.12.99"
# What the fake commit step reads back as the release commit.
RELEASE_SHA = "0123456789abcdef0123456789abcdef01234567"
# HEAD while the host suite runs, before the release commit.
SINCE = "89abcdef0123456789abcdef0123456789abcdef"
IMPACT_MODULE = "src/aiworkhub/alpha.py"
IMPACT_TEST = "tests/test_alpha.py"
IMPACT_NODE = f"{IMPACT_TEST}::test_alpha"
WORK = "tests/test_work.py"
LATER = "tests/test_later.py"
PASSED = (f"{WORK}::test_passed_one", f"{WORK}::test_passed_two")
FAILED = f"{WORK}::test_failed"
SKIPPED = f"{WORK}::test_skipped"
STARTED = f"{WORK}::test_started"
NEVER_STARTED = (f"{LATER}::test_never_one", f"{LATER}::test_never_two")
# Why the normal selection of every rerun below is the whole suite: only a record narrows.
FULL_REASON = "global_invalidator:conftest.py"
NORMAL = f"selector_full_suite:{FULL_REASON}"
SCRATCH = f".scratch/release/{VERSION}"
HOST_RECORD = f"{SCRATCH}/host_tests_progress.jsonl"
WSL_RECORD = f"{SCRATCH}/wsl_tests_progress.jsonl"
# What any other run streams to instead, a record of its own that only a stall reads: a
# narrowed or a resumed run's, and a serial rerun's.
HOST_IN_FLIGHT = f"{SCRATCH}/host_tests_inflight.jsonl"
HOST_RERUN_IN_FLIGHT = f"{SCRATCH}/host_tests_rerun_inflight.jsonl"
WSL_IN_FLIGHT = f"{SCRATCH}/wsl_tests_inflight.jsonl"
WSL_RERUN_IN_FLIGHT = f"{SCRATCH}/wsl_tests_rerun_inflight.jsonl"
STALLED = "stalled 1200 s (no new output, no new test directory), process tree ended"
SUMMARY_HEADER = "=========================== short test summary info ============================"


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="")


def _pytest(cwd: Path, *args: str) -> subprocess.CompletedProcess[str]:
    """A real pytest in ``cwd`` that loads the plugin: ``cwd``'s own pytest.ini pins the
    rootdir, and with autoload off and no PYTEST_* variable inherited no other plugin joins."""

    _write(cwd / "pytest.ini", "[pytest]\n")
    env = {key: value for key, value in os.environ.items() if not key.startswith("PYTEST_")}
    env["PYTEST_DISABLE_PLUGIN_AUTOLOAD"] = "1"
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["PYTHONPATH"] = os.pathsep.join(filter(None, (str(SRC), os.environ.get("PYTHONPATH"))))
    argv = [sys.executable, "-m", "pytest", "-c", "pytest.ini", "-p", "no:cacheprovider"]
    return subprocess.run(
        [*argv, "-p", progress.__name__, *args],
        cwd=cwd,
        env=env,
        capture_output=True,
        text=True,
        timeout=300,
        check=False,
    )


def _lines(path: Path) -> list[dict[str, Any]]:
    """Every complete line of the record at ``path`` after its header."""

    return [json.loads(line) for line in path.read_bytes().split(b"\n")[1:-1]]


def _feed(path: Path, outcomes: dict[str, str | None], *, collected: int | None = None) -> None:
    """Drive the plugin's own hooks as pytest does in the reporting process.

    The run first collects ``collected`` nodes, when given. Each node starts and reports its
    phases; one without an outcome stops after its setup, where a kill leaves it.
    """

    plugin = progress.NodeProgress(path, reports=True)
    if collected is not None:
        plugin.pytest_collection_finish(SimpleNamespace(items=[None] * collected))
    for node, outcome in outcomes.items():
        plugin.pytest_runtest_logstart(node)
        if outcome is None:
            phases = [("passed", "setup")]
        elif outcome == "skipped":
            phases = [("skipped", "setup"), ("passed", "teardown")]
        else:
            phases = [("passed", "setup"), (outcome, "call"), ("passed", "teardown")]
        for result, when in phases:
            report = SimpleNamespace(nodeid=node, outcome=result, when=when)
            plugin.pytest_runtest_logreport(report)
    plugin.close()
    assert plugin.stopped == ""


# -- the plugin streams each node to disk --------------------------------------------------

KILLED_SUITE = """\
import os

import pytest


def test_pass():
    pass


def test_fail():
    assert False


@pytest.mark.skip(reason="not here")
def test_skip():
    pass


@pytest.fixture
def broken():
    raise RuntimeError("its setup fails")


def test_setup_error(broken):
    pass


@pytest.mark.parametrize("value", [1, 2])
def test_param(value):
    pass


def test_killed():
    os._exit(9)


def test_never_started():
    pass
"""


def test_the_plugin_writes_one_line_per_node_and_a_kill_keeps_every_finished_one(
    tmp_path: Path,
) -> None:
    _write(tmp_path / "test_suite.py", KILLED_SUITE)
    record = tmp_path / "progress.jsonl"
    progress.write_header(record, {"passed": []}, "digest")

    done = _pytest(tmp_path, "-q", f"{progress.OPTION}={record}", "test_suite.py")

    # The test that ends the process ends it at once: no teardown, no summary, no flush.
    assert done.returncode == 9, done.stdout + done.stderr
    node = "test_suite.py::{}".format
    finished = {
        node("test_pass"): ("passed", "call"),
        node("test_fail"): ("failed", "call"),
        node("test_skip"): ("skipped", "setup"),
        node("test_setup_error"): ("failed", "setup"),
        node("test_param[1]"): ("passed", "call"),
        node("test_param[2]"): ("passed", "call"),
    }
    lines = _lines(record)
    # First the one collected line, all eight nodes (NF-2026-01147); then one start line per
    # node that started and one finish line per node that finished, in the order they ran.
    # The killed node started and never finished; the last one never started.
    assert lines[0] == {"event": "collected", "count": 8}
    starts = [line["nodeid"] for line in lines if line["event"] == "start"]
    finishes = [line for line in lines if line["event"] == "finish"]
    assert len(lines) == 1 + len(starts) + len(finishes)
    assert starts == [*finished, node("test_killed")]
    assert [line["nodeid"] for line in finishes] == list(finished)
    assert {line["nodeid"]: (line["outcome"], line["when"]) for line in finishes} == finished
    parsed, why = progress.read_record(record)
    assert why == "" and parsed is not None
    assert parsed.outcomes == finished
    assert parsed.in_flight == (node("test_killed"),)
    assert parsed.collected == 8
    assert parsed.passed == {node("test_pass"), node("test_param[1]"), node("test_param[2]")}

    # A kill in the middle of a write leaves the last line without its newline: the record
    # reads up to the last complete line, so that node still counts as unfinished.
    with record.open("ab") as handle:
        handle.write(b'{"event":"finish","nodeid":"test_suite.py::test_killed","outc')
    assert progress.read_record(record) == (parsed, "")
    # A complete line that is no record line makes the whole record unusable.
    head, _, body = record.read_bytes().partition(b"\n")
    record.write_bytes(head + b"\nnot json\n" + body)
    assert progress.read_record(record) == (None, "record_unreadable:line_2:invalid_json")


def test_under_xdist_only_the_controller_writes_and_every_worker_skips_the_carried_nodes(
    tmp_path: Path,
) -> None:
    pytest.importorskip("xdist")
    files = ("test_one.py", "test_two.py")
    for name in files:
        _write(tmp_path / name, "".join(f"def test_{index}():\n    pass\n\n\n" for index in range(4)))
    every = [f"{name}::test_{index}" for name in files for index in range(4)]
    carried = [every[0], every[5]]
    record = tmp_path / "progress.jsonl"
    progress.write_header(record, {"passed": carried}, "digest")

    done = _pytest(tmp_path, "-q", "-p", "xdist.plugin", "-n", "2", f"{progress.OPTION}={record}")

    assert done.returncode == 0, done.stdout + done.stderr
    ran = [node for node in every if node not in carried]
    lines = _lines(record)
    # Each worker deselected what the header carries, and the controller alone wrote the
    # count of what the first worker collected, once, then one start and one finish line for
    # every other node: no worker wrote a line.
    assert lines[0] == {"event": "collected", "count": len(ran)}
    assert len(lines) == 1 + 2 * len(ran)
    assert sorted(line["nodeid"] for line in lines if line["event"] == "start") == ran
    finishes = [line for line in lines if line["event"] == "finish"]
    assert sorted(line["nodeid"] for line in finishes) == ran
    assert {(line["outcome"], line["when"]) for line in finishes} == {("passed", "call")}
    parsed, why = progress.read_record(record)
    assert why == "" and parsed is not None and parsed.in_flight == ()
    assert parsed.collected == len(ran) and parsed.passed == set(every)


def test_a_header_that_cannot_be_read_carries_nothing_and_none_is_written_unreadable(
    tmp_path: Path,
) -> None:
    record = tmp_path / "progress.jsonl"
    assert progress.carried_passed(record) == frozenset()
    assert progress.read_record(record) == (None, "")
    # A header read_record would refuse is never written.
    with pytest.raises(ValueError):
        progress.write_header(record, {"passed": "tests"}, "digest")
    assert not record.exists() and list(tmp_path.iterdir()) == []
    # A header without its newline, or of another schema, carries nothing.
    record.write_bytes(b'{"schema_id":"other","inputs":{"passed":["t.py::t"]},"inputs_digest":""}')
    assert progress.carried_passed(record) == frozenset()
    assert progress.read_record(record) == (None, "record_unreadable:no_header")
    record.write_bytes(b'{"schema_id":"other","inputs":{"passed":["t.py::t"]},"inputs_digest":""}\n')
    assert progress.carried_passed(record) == frozenset()
    assert progress.read_record(record) == (
        None,
        "record_unreadable:line_1:header_schema_mismatch",
    )


# -- the cut resumes each suite from its record ---------------------------------------------


@pytest.fixture(scope="module")
def loaded() -> ModuleType:
    """scripts/release_cut.py loaded by path, as every release cut test loads it."""

    spec = importlib.util.spec_from_file_location("aiworkhub_release_cut_nf01131", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    # Its dataclasses resolve their string annotations through sys.modules.
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def cut(loaded: ModuleType, monkeypatch: pytest.MonkeyPatch) -> ModuleType:
    """The script with no git behind it: no revision's blobs can be read and HEAD is SINCE."""

    _, impact = loaded._impact_modules()

    def unreadable(_root: Path, rev: str, _paths: Sequence[str]) -> dict[str, bytes | None]:
        raise impact.SelectionError(f"git_failed:cat-file:128:{rev}")

    monkeypatch.setattr(impact, "read_blobs", unreadable)
    monkeypatch.setattr(loaded.ReleaseCut, "_head_commit", lambda _self: SINCE)
    return loaded


def _release_files(root: Path) -> None:
    """The release files of a cut from CURRENT to VERSION, which a rerun restores first."""

    def dumped(value: Any) -> str:
        return json.dumps(value, indent=2) + "\n"

    dash = "\u2014"
    package = {"registryType": "pypi", "identifier": "aiworkhub", "version": CURRENT}
    lock = {
        "name": "aiworkhub",
        "version": CURRENT,
        "packages": {"": {"name": "aiworkhub", "version": CURRENT}},
    }
    files = {
        "src/aiworkhub/_version.py": f'__version__ = "{CURRENT}"\n',
        "vscode-extension/package.json": dumped({"name": "aiworkhub", "version": CURRENT}),
        "vscode-extension/package-lock.json": dumped(lock),
        "vscode-extension/extension.js": f'const EXPECTED_MCP_PACKAGE_VERSION = "{CURRENT}";\n',
        "server.json": dumped(
            {"name": "io.github.shrec/aiworkhub", "version": CURRENT, "packages": [package]}
        ),
        "CHANGELOG.md": (
            f"# Changelog\n\n## [{VERSION}] - 2026-11-07\n\n- One release cut script.\n\n"
            f"## [{CURRENT}] - 2026-11-06\n\n- Older.\n"
        ),
        "vscode-extension/CHANGELOG.md": (
            f"# Changelog\n\n## {VERSION} {dash} 2026-11-07\n\n- One release cut script.\n"
        ),
        "README.md": f"# AIWorkHub\n\n## What's new in {VERSION} {dash} 2026-11-07\n\n- Cut.\n",
        "vscode-extension/README.md": (
            f"# AIWorkHub\n\n## What's new in {VERSION} {dash} 2026-11-07\n\n- Cut.\n"
        ),
    }
    for relative, text in files.items():
        _write(root / relative, text)


def _invariant_nodes(cut: ModuleType) -> list[str]:
    neighbours, _ = cut._impact_modules()
    return [f"{test}::test_alpha" for test in neighbours.INVARIANT_TESTS]


def _suite(cut: ModuleType) -> list[str]:
    """Every node of the repository _repo writes, sorted."""

    nodes = [*_invariant_nodes(cut), IMPACT_NODE, *PASSED, FAILED, SKIPPED, STARTED]
    return sorted([*nodes, *NEVER_STARTED])


def _repo(cut: ModuleType, root: Path) -> Path:
    """A cut repository whose map records IMPACT_MODULE as it is on disk now."""

    _release_files(root)
    neighbours, impact = cut._impact_modules()
    _write(root / IMPACT_MODULE, "def alpha():\n    return 1\n")
    for test in (*neighbours.INVARIANT_TESTS, IMPACT_TEST):
        _write(root / test, "def test_alpha():\n    pass\n")
    for file, nodes in ((WORK, (*PASSED, FAILED, SKIPPED, STARTED)), (LATER, NEVER_STARTED)):
        names = [node.partition("::")[2] for node in nodes]
        _write(root / file, "".join(f"def {name}():\n    pass\n\n\n" for name in names))
    digests = {IMPACT_MODULE: impact.content_digest((root / IMPACT_MODULE).read_bytes())}
    payload = {"schema_id": impact.SCHEMA_ID, "digests": digests}
    _write(impact.map_directory(root) / impact.MAP_FILE_NAME, json.dumps(payload))
    return root


def _guarded(argv: Sequence[str]) -> tuple[str, list[str]]:
    """The directory and the command of one ``sh -c 'cd -- DIR || exit 97; exec CMD'`` call."""

    assert len(argv) == 5 and list(argv[:4]) == ["wsl", "-e", "sh", "-c"], argv
    guard, separator, command = argv[4].partition(" || exit 97; exec ")
    assert separator and guard.startswith("cd -- "), argv[4]
    (directory,) = shlex.split(guard[len("cd -- ") :])
    return directory, shlex.split(command)


def _label(argv: Sequence[str]) -> str:
    """A short stable name for one command."""

    argv = list(argv)
    if argv[0] == "git":
        if argv[1] == "rev-parse" and argv[-1] == "HEAD":
            return "git rev-parse HEAD"
        return f"git {argv[1]}"
    if argv[0] == "wsl":
        inner = _guarded(argv)[1] if argv[1:3] == ["-e", "sh"] else argv[argv.index("-e") + 1 :]
        return "wsl pytest" if "pytest" in inner else f"wsl {inner[0]}"
    if argv[0] == "npm":
        return "npm package"
    if argv[1:3] == ["-m", "pytest"]:
        return "pytest"
    if len(argv) > 2 and argv[1] == "scripts/release_receipt.py":
        return f"receipt {argv[2]}"
    raise AssertionError(f"the cut ran an unexpected command: {argv}")


class FakeRunner:
    """Records every command; answers from ``responses`` by label, else as a passing cut.

    A response may be a callable of the argv: what it returns answers the command. A suite
    run that exits 0 or 1 leaves its record the collected line (_count_what_it_streamed).
    """

    def __init__(self, cut: ModuleType, root: Path, responses: dict[str, Any] | None = None):
        self.cut = cut
        self.root = root
        self.responses = dict(responses or {})
        self.calls: list[tuple[str, ...]] = []

    def __call__(
        self, argv: Sequence[str], *, cwd: Path, env: Any = None, timeout: float | None = None
    ) -> Any:
        call = tuple(argv)
        self.calls.append(call)
        name = _label(call)
        response = self.responses.get(name)
        if callable(response):
            response = response(call)
        done = response if response is not None else self._passing(name, call)
        if name in ("pytest", "wsl pytest") and done.returncode in self.cut.PYTEST_VERDICT_EXITS:
            _count_what_it_streamed(self.root, call)
        return done

    def _passing(self, name: str, call: tuple[str, ...]) -> Any:
        completed = self.cut.Completed
        if name == "git symbolic-ref":
            return completed(0, "main\n")
        if name == "git rev-parse":
            return completed(1)  # --verify of an absent tag
        if name == "git rev-parse HEAD":
            return completed(0, f"{RELEASE_SHA}\n")
        if name == "git describe":
            return completed(0, f"{IMPACT_BASE}\n")
        if name == "wsl wslpath":
            windows = Path(call[-1])
            return completed(0, f"{LINUX_ROOT}/{windows.relative_to(self.root).as_posix()}\n")
        if name == "git archive":
            output = next(token for token in call if token.startswith("--output="))
            Path(output.split("=", 1)[1]).write_bytes(b"tar")
            return completed(0)
        if name == "npm package":
            _write(self.root / "vscode-extension" / "dist" / f"aiworkhub-{VERSION}.vsix", "vsix")
            return completed(0)
        if name in ("pytest", "wsl pytest"):
            return completed(0, "........\n12 passed in 1.00s\n")
        return completed(0)

    def argv_of(self, name: str) -> list[tuple[str, ...]]:
        return [call for call in self.calls if _label(call) == name]


class Selector:
    """Stands in for test_impact_select.select_tests(root, base): one answer per base."""

    def __init__(self, answers: dict[str, Any]) -> None:
        self.answers = answers
        self.calls: list[tuple[Path, str]] = []

    def __call__(self, root: Path, base: str) -> Any:
        self.calls.append((root, base))
        return self.answers[base]


def _selection(cut: ModuleType, *, full: str = "") -> Any:
    """A selector answer: the whole suite for ``full``, else IMPACT_NODE for IMPACT_MODULE."""

    _, impact = cut._impact_modules()
    if full:
        return impact.Selection(True, (full,), {}, (IMPACT_MODULE,))
    picked = {IMPACT_NODE: (f"executes:{IMPACT_MODULE}::alpha",)}
    return impact.Selection(False, (), picked, (IMPACT_MODULE,))


def _run_cut(
    cut: ModuleType, root: Path, *, runner: FakeRunner, selector: Selector, python: str = "python"
) -> tuple[int, dict[str, Any]]:
    lines: list[str] = []
    host = cut.Host(
        root=root,
        runner=runner,
        python=python,
        cpu_count=16,
        env={"PATH": "fake-bin"},
        is_windows=True,
        out=lines.append,
        impact_selector=selector,
    )
    code = cut.main([VERSION], host=host)
    return code, json.loads(lines[-1])


def _after_basetemp(argv: Sequence[str]) -> list[str]:
    """What one suite run ran: the tokens after its basetemp."""

    index = next(i for i, token in enumerate(argv) if token.startswith("--basetemp="))
    return list(argv[index + 1 :])


def _record_path(root: Path, call: Sequence[str]) -> Path:
    """The progress record one suite command names, as a path on this host."""

    tokens = _guarded(call)[1] if call[0] == "wsl" else list(call)
    prefix = f"{progress.OPTION}="
    (value,) = [token[len(prefix) :] for token in tokens if token.startswith(prefix)]
    if call[0] == "wsl":
        return root / PurePosixPath(value).relative_to(LINUX_ROOT)
    return Path(value)


def _count_what_it_streamed(root: Path, call: Sequence[str]) -> None:
    """NF-2026-01147: the collected line of a fake suite run that exited 0 or 1.

    A real run's plugin writes one before any node starts. A response that streams its run
    (_crash_ended) writes its count with it; for a run that streamed nothing to the record
    it names, this writes the count of what it streamed: none.
    """

    tokens = _guarded(call)[1] if call[0] == "wsl" else list(call)
    if not any(token.startswith(f"{progress.OPTION}=") for token in tokens):
        return
    path = _record_path(root, call)
    record, _ = progress.read_record(path)
    if record is None or record.collected is not None or record.outcomes or record.in_flight:
        return
    plugin = progress.NodeProgress(path, reports=True)
    plugin.pytest_collection_finish(SimpleNamespace(items=[]))
    plugin.close()


def _killed(cut: ModuleType, root: Path) -> Callable[[tuple[str, ...]], Any]:
    """A suite run the stall guard ended: LATER's nodes never started, STARTED never ended."""

    def respond(call: tuple[str, ...]) -> Any:
        outcomes: dict[str, str | None] = {
            node: "passed" for node in (*_invariant_nodes(cut), IMPACT_NODE, *PASSED)
        }
        outcomes.update({FAILED: "failed", SKIPPED: "skipped", STARTED: None})
        _feed(_record_path(root, call), outcomes)
        return cut.Completed(-1, "..F.s", f"{STALLED}; in flight: {STARTED}")

    return respond


def _in_turn(*answers: Any) -> Callable[[tuple[str, ...]], Any]:
    """A response answering each call with the next of ``answers``, then as a passing cut."""

    pending = list(answers)

    def respond(_call: tuple[str, ...]) -> Any:
        return pending.pop(0) if pending else None

    return respond


def _killed_host_cut(cut: ModuleType, root: Path) -> None:
    """Cut VERSION until the stall guard ends its host suite, then restore what the bump wrote.

    Its normal selection is the whole suite, as the rerun's is, so only a record narrows.
    """

    runner = FakeRunner(cut, root, {"pytest": _killed(cut, root)})
    selector = Selector({IMPACT_BASE: _selection(cut, full=FULL_REASON)})
    code, summary = _run_cut(cut, root, runner=runner, selector=selector)
    assert code == 1 and summary["failed_step"] == "host_tests", summary["reason"]
    # The stall line names the node still running, and no resume record entry was written.
    assert summary["reason"].startswith(f"pytest exited -1: {STALLED}; in flight: {STARTED}")
    assert not (root / SCRATCH / cut.RESUME_RECORD).exists()
    _release_files(root)  # the recovery line's checkout of what the bump rewrote


def _collected(root: Path) -> list[str]:
    """The node ids a real pytest collects from tests/ with the plugin reading HOST_RECORD."""

    record = f"{progress.OPTION}={root / HOST_RECORD}"
    done = _pytest(root, "--collect-only", "-q", record, "tests")
    assert done.returncode == 0, done.stdout + done.stderr
    return sorted(line for line in done.stdout.splitlines() if "::" in line)


def test_the_cut_names_the_plugin_and_its_option_as_the_plugin_does(cut: ModuleType) -> None:
    assert cut.NODE_PROGRESS_PLUGIN == progress.__name__
    assert cut.NODE_PROGRESS_OPTION == progress.OPTION
    assert f"-p {cut.NODE_PROGRESS_PLUGIN}" in (progress.__doc__ or "")


def test_a_matching_rerun_runs_only_the_unfinished_failed_and_changed_since_nodes(
    cut: ModuleType, tmp_path: Path
) -> None:
    root = _repo(cut, tmp_path / "repo")
    _killed_host_cut(cut, root)
    record, why = progress.read_record(root / HOST_RECORD)
    assert why == "" and record is not None
    assert record.inputs["since"] == SINCE and record.in_flight == (STARTED,)
    # The kill came in the middle of a write: the last line lacks its newline.
    with (root / HOST_RECORD).open("ab") as handle:
        handle.write(b'{"event":"start","nodeid":"tests/test_lat')
    runner = FakeRunner(cut, root)
    selector = Selector({IMPACT_BASE: _selection(cut, full=FULL_REASON), SINCE: _selection(cut)})

    code, summary = _run_cut(cut, root, runner=runner, selector=selector)

    assert code == 0, summary["reason"]
    (argv,) = runner.argv_of("pytest")
    # The whole suite once more, but for what the record holds as passed and no change
    # since its commit selects.
    assert _after_basetemp(argv) == ["tests"]
    assert f"{progress.OPTION}={root / HOST_RECORD}" in argv
    # A run that skips nodes cannot record the map, so it does not load the recorder.
    assert cut.TEST_IMPACT_RECORDER_PLUGIN not in argv
    assert selector.calls == [(root, IMPACT_BASE), (root, SINCE)]
    assert summary["test_selection"] == {
        "lane": "resume",
        "base_tag": IMPACT_BASE,
        "selected_count": None,
        "fallback_reason": f"{NORMAL};host_tests_progress_resumed:since:{SINCE[:12]}:passed:2",
    }
    # The rerun's own record starts with what it carries, keyed by this cut's inputs.
    record, why = progress.read_record(root / HOST_RECORD)
    assert why == "" and record is not None
    assert record.carried == PASSED and record.inputs["since"] == SINCE
    assert record.inputs_digest == cut._resume_digest(record.inputs)
    # What a real pytest runs from that record: every node not recorded as passed (failed,
    # skipped, started and never finished, never started) and every node a change since the
    # commit selects: IMPACT_NODE, and each invariant test, which that selection always holds.
    assert _collected(root) == sorted(set(_suite(cut)) - set(PASSED))


def _edit_the_header(root: Path) -> None:
    """Carry one more node than the header's digest vouches for."""

    path = root / HOST_RECORD
    head, _, body = path.read_bytes().partition(b"\n")
    header = json.loads(head)
    header["inputs"]["passed"] = [FAILED]
    path.write_bytes(json.dumps(header).encode("ascii") + b"\n" + body)


def _forget_the_commit(root: Path) -> None:
    """A header naming no commit, as a host run with --allow-dirty paths dirty writes it."""

    path = root / HOST_RECORD
    head, _, body = path.read_bytes().partition(b"\n")
    header = json.loads(head)
    header["inputs"]["since"] = None
    path.write_bytes(json.dumps(header).encode("ascii") + b"\n" + body)


def _break_a_line(root: Path) -> None:
    path = root / HOST_RECORD
    head, _, body = path.read_bytes().partition(b"\n")
    path.write_bytes(head + b'\n{"event":"start"}\n' + body)


@pytest.mark.parametrize(
    ("arrange", "python", "why"),
    [
        (None, "python3.12", "inputs_digest_mismatch"),
        (_edit_the_header, "python", "inputs_digest_mismatch"),
        (_forget_the_commit, "python", "no_commit_recorded"),
        (_break_a_line, "python", "record_unreadable:line_2:event_schema_mismatch"),
    ],
    ids=["other_interpreter", "edited_header", "no_commit", "unreadable_line"],
)
def test_a_record_that_does_not_match_or_cannot_be_read_runs_the_full_suite(
    cut: ModuleType,
    tmp_path: Path,
    arrange: Callable[[Path], None] | None,
    python: str,
    why: str,
) -> None:
    root = _repo(cut, tmp_path / "repo")
    _killed_host_cut(cut, root)
    if arrange is not None:
        arrange(root)
    runner = FakeRunner(cut, root)
    selector = Selector({IMPACT_BASE: _selection(cut, full=FULL_REASON), SINCE: _selection(cut)})

    code, summary = _run_cut(cut, root, runner=runner, selector=selector, python=python)

    assert code == 0, summary["reason"]
    (argv,) = runner.argv_of("pytest")
    assert _after_basetemp(argv) == ["tests"]
    # Nothing narrows that run, so it records the map as any whole-suite run does.
    assert cut.TEST_IMPACT_RECORDER_PLUGIN in argv
    # A record no check vouches for is never asked what changed since its commit.
    assert selector.calls == [(root, IMPACT_BASE)]
    assert summary["test_selection"] == {
        "lane": "full_suite",
        "base_tag": IMPACT_BASE,
        "selected_count": None,
        "fallback_reason": f"{NORMAL};host_tests_progress_skipped:{why}",
    }
    record, _ = progress.read_record(root / HOST_RECORD)
    assert record is not None and record.carried == ()
    assert _collected(root) == _suite(cut)


# -- NF-2026-01148: what the cut cannot resume from never masks what it can carry ------------


def _unusable_resume_record(cut: ModuleType, root: Path, entry: dict[str, Any] | None) -> None:
    """A resume record whose host_tests ``entry`` this cut skips, or one it cannot read."""

    steps = {"host_tests": entry}
    text = "{" if entry is None else json.dumps({"schema_id": cut.RESUME_SCHEMA_ID, "steps": steps})
    _write(root / SCRATCH / cut.RESUME_RECORD, text)


@pytest.mark.parametrize(
    ("entry", "notes"),
    [
        (
            {"inputs": {"since": SINCE, "failed": []}, "inputs_digest": "0" * 64},
            "host_tests_resume_skipped:inputs_digest_mismatch",
        ),
        (
            {"inputs": {"since": None, "failed": []}, "inputs_digest": ""},
            "host_tests_resume_skipped:no_commit_recorded",
        ),
        (None, "host_tests_resume_skipped:record_unreadable:invalid_json"),
    ],
    ids=["digest_mismatch", "no_commit", "unreadable_record"],
)
def test_a_resume_entry_the_cut_skips_still_carries_what_the_progress_record_holds(
    cut: ModuleType, tmp_path: Path, entry: dict[str, Any] | None, notes: str
) -> None:
    """A skipped entry used to fill the host suite's note, so _carry was never asked and the
    whole suite ran again although a later killed run had recorded what it finished."""

    root = _repo(cut, tmp_path / "repo")
    _killed_host_cut(cut, root)
    _unusable_resume_record(cut, root, entry)
    runner = FakeRunner(cut, root)
    selector = Selector({IMPACT_BASE: _selection(cut, full=FULL_REASON), SINCE: _selection(cut)})

    code, summary = _run_cut(cut, root, runner=runner, selector=selector)

    assert code == 0, summary["reason"]
    (argv,) = runner.argv_of("pytest")
    assert _after_basetemp(argv) == ["tests"]
    assert f"{progress.OPTION}={root / HOST_RECORD}" in argv
    assert cut.TEST_IMPACT_RECORDER_PLUGIN not in argv
    # The skipped entry is never asked what changed since its commit; the record is.
    assert selector.calls == [(root, IMPACT_BASE), (root, SINCE)]
    # The reason names both, the skipped entry first; an unreadable record skips WSL's too.
    wsl = ";wsl_tests_resume_skipped:record_unreadable:invalid_json" if entry is None else ""
    assert summary["test_selection"] == {
        "lane": "resume",
        "base_tag": IMPACT_BASE,
        "selected_count": None,
        "fallback_reason": (
            f"{NORMAL};{notes};host_tests_progress_resumed:since:{SINCE[:12]}:passed:2{wsl}"
        ),
    }
    record, why = progress.read_record(root / HOST_RECORD)
    assert why == "" and record is not None and record.carried == PASSED


def test_an_old_map_holding_basetemp_reads_still_narrows_the_cut(
    cut: ModuleType, tmp_path: Path
) -> None:
    """The 0.13.26 map held what its suite read back from its basetemp under .scratch/, which
    every cut rewrites, so each cut ran the whole suite for
    impact_map_stale_dependency:.scratch/...: an ignored path is no dependency."""

    root = _repo(cut, tmp_path / "repo")
    _, impact = cut._impact_modules()
    path = impact.map_directory(root) / impact.MAP_FILE_NAME
    payload = json.loads(path.read_text(encoding="utf-8"))
    payload["digests"][f"{SCRATCH}/b/popen-gw0/nf011630/report.xml"] = impact.content_digest(b"x")
    _write(path, json.dumps(payload))
    runner = FakeRunner(cut, root)
    selector = Selector({IMPACT_BASE: _selection(cut)})

    code, summary = _run_cut(cut, root, runner=runner, selector=selector)

    assert code == 0, summary["reason"]
    assert summary["test_selection"]["lane"] == cut.LANE_IMPACT_MAP
    assert summary["test_selection"]["fallback_reason"] is None


@pytest.mark.parametrize("changed", [False, True], ids=["unchanged", "changed"])
def test_a_map_older_than_the_record_keeps_the_passed_nodes_only_of_an_unchanged_tree(
    cut: ModuleType, tmp_path: Path, changed: bool
) -> None:
    """NF-2026-03322, the 0.13.61 cut: a suite a crashed worker ends writes no map, so the map stays the one an
    earlier commit's suite wrote. The rerun on the same commit then ran every node once more for
    impact_map_stale_dependency although no edge of the map was needed."""

    root = _repo(cut, tmp_path / "repo")
    _killed_host_cut(cut, root)
    _, impact = cut._impact_modules()
    dependency = "src/aiworkhub/gamma.py"
    _write(root / dependency, "GAMMA = 2\n")
    path = impact.map_directory(root) / impact.MAP_FILE_NAME
    payload = json.loads(path.read_text(encoding="utf-8"))
    payload["digests"][dependency] = impact.content_digest(b"GAMMA = 1\n")
    _write(path, json.dumps(payload))
    # The real selector answers an unchanged tree with every test that map's drift reaches.
    drifted = {node: (f"drift:imports:{dependency}",) for node in (IMPACT_NODE, *PASSED)}
    since = _selection(cut) if changed else impact.Selection(False, (), drifted, ())
    runner = FakeRunner(cut, root)
    selector = Selector({IMPACT_BASE: _selection(cut, full=FULL_REASON), SINCE: since})

    code, summary = _run_cut(cut, root, runner=runner, selector=selector)

    assert code == 0, summary["reason"]
    reason = summary["test_selection"]["fallback_reason"]
    if changed:
        assert f"host_tests_progress_skipped:impact_map_stale_dependency:{dependency}" in reason
        return
    assert f"host_tests_progress_resumed:since:{SINCE[:12]}:passed:3" in reason
    # IMPACT_NODE too: nothing changed since its commit selects it again.
    record, why = progress.read_record(root / HOST_RECORD)
    assert why == "" and record is not None and set(record.carried) == {IMPACT_NODE, *PASSED}


def test_a_wsl_suite_killed_mid_run_resumes_from_its_record_beside_the_host_entry(
    cut: ModuleType, tmp_path: Path
) -> None:
    root = _repo(cut, tmp_path / "repo")
    runner = FakeRunner(cut, root, {"wsl pytest": _killed(cut, root)})
    selector = Selector({IMPACT_BASE: _selection(cut, full=FULL_REASON)})
    code, summary = _run_cut(cut, root, runner=runner, selector=selector)
    assert code == 1 and summary["failed_step"] == "wsl_tests", summary["reason"]
    # The WSL suite loads the plugin and appends to the record as WSL names it.
    command = _guarded(runner.argv_of("wsl pytest")[0])[1]
    plugin = command.index("-p", command.index("-n"))
    assert command[plugin : plugin + 3] == [
        "-p",
        progress.__name__,
        f"{progress.OPTION}={LINUX_ROOT}/{WSL_RECORD}",
    ]
    # Each record names the commit its run's tree is described by: the host suite's HEAD
    # before the release commit, the WSL suite's the release commit it archived.
    host_record, _ = progress.read_record(root / HOST_RECORD)
    wsl_record, _ = progress.read_record(root / WSL_RECORD)
    assert host_record is not None and host_record.inputs["since"] == SINCE
    assert wsl_record is not None and wsl_record.inputs["since"] == RELEASE_SHA
    assert wsl_record.in_flight == (STARTED,)
    _release_files(root)  # the recovery line's reset and checkout
    runner = FakeRunner(cut, root)
    selector = Selector(
        {IMPACT_BASE: _selection(cut, full=FULL_REASON), RELEASE_SHA: _selection(cut)}
    )

    code, summary = _run_cut(cut, root, runner=runner, selector=selector)

    assert code == 0, summary["reason"]
    (suite,) = runner.argv_of("wsl pytest")
    assert _after_basetemp(_guarded(suite)[1]) == ["tests"]
    # The host suite passed there, so it resumes from its resume record entry as before; the
    # WSL suite, which ended without a verdict, from its progress record.
    assert summary["test_selection"]["fallback_reason"] == (
        f"{NORMAL};host_tests_resumed:since:{RELEASE_SHA[:12]}:failed:0;"
        f"wsl_tests_progress_resumed:since:{RELEASE_SHA[:12]}:passed:2"
    )
    wsl_record, _ = progress.read_record(root / WSL_RECORD)
    assert wsl_record is not None and wsl_record.carried == PASSED


def test_the_wsl_step_its_plan_and_a_later_caller_build_one_suite_command(
    cut: ModuleType, tmp_path: Path
) -> None:
    """The record WSL names is derived inside _wsl_test_command, never passed to it, so
    whoever builds the command after the step, the plan among them, builds what ran."""

    root = _repo(cut, tmp_path / "repo")
    runner = FakeRunner(cut, root)
    host = cut.Host(
        root=root,
        runner=runner,
        python="python",
        cpu_count=16,
        env={"PATH": "fake-bin"},
        is_windows=True,
        out=lambda _line: None,
    )
    release = cut.ReleaseCut(cut.Options(VERSION), host)

    result = release._run_step("wsl_tests")

    assert result.status == "ok", result.detail
    (suite,) = runner.argv_of("wsl pytest")
    assert suite[4] == cut._wsl_guarded_script(release.wsl_tree, release._wsl_test_command())
    assert f"{progress.OPTION}={LINUX_ROOT}/{WSL_RECORD}" in _guarded(suite)[1]
    assert shlex.join(release._wsl_test_command()) in release._plan("wsl_tests")
    # The step wrote the header the run appended to; the serial rerun of nodes names a
    # record of its own instead, which no carry reads.
    record, why = progress.read_record(root / WSL_RECORD)
    assert why == "" and record is not None and record.carried == ()
    rerun = release._wsl_test_command(["tests/test_x.py::test_x"])
    assert f"{progress.OPTION}={LINUX_ROOT}/{WSL_RERUN_IN_FLIGHT}" in rerun
    assert f"{progress.OPTION}={LINUX_ROOT}/{WSL_RECORD}" not in rerun


def test_a_carried_run_pytest_collects_nothing_in_runs_again_skipping_nothing(
    cut: ModuleType, tmp_path: Path
) -> None:
    root = _repo(cut, tmp_path / "repo")
    _killed_host_cut(cut, root)
    nothing = cut.Completed(5, "\nno tests ran in 0.50s\n")
    runner = FakeRunner(cut, root, {"pytest": _in_turn(nothing)})
    selector = Selector({IMPACT_BASE: _selection(cut, full=FULL_REASON), SINCE: _selection(cut)})

    code, summary = _run_cut(cut, root, runner=runner, selector=selector)

    assert code == 0, summary["reason"]
    carried, whole = runner.argv_of("pytest")
    assert cut.TEST_IMPACT_RECORDER_PLUGIN not in carried
    assert cut.TEST_IMPACT_RECORDER_PLUGIN in whole and _after_basetemp(whole) == ["tests"]
    assert summary["test_selection"] == {
        "lane": "full_suite",
        "base_tag": IMPACT_BASE,
        "selected_count": None,
        "fallback_reason": f"{NORMAL};host_tests_progress_dropped:pytest_exit_5",
    }
    record, _ = progress.read_record(root / HOST_RECORD)
    assert record is not None and record.carried == ()


def _crash_ended(cut: ModuleType, root: Path) -> Callable[[tuple[str, ...]], Any]:
    """NF-2026-01147: a suite run a crashed worker ended under --max-worker-restart=0.

    It collected every node of the suite. STARTED's worker crashed, so xdist reported it
    failed in its crash phase, LATER's nodes were never handed out, and pytest exited 1 naming
    both failed nodes, as after tests that merely failed. The serial rerun of those nodes
    passes.
    """

    def respond(call: tuple[str, ...]) -> Any:
        command = _guarded(call)[1] if call[0] == "wsl" else list(call)
        if command[command.index("-n") + 1] == "0":
            return cut.Completed(0, ".\n1 passed in 0.10s\n")
        record = _record_path(root, call)
        outcomes: dict[str, str | None] = {
            node: "passed" for node in (*_invariant_nodes(cut), IMPACT_NODE, *PASSED)
        }
        outcomes.update({FAILED: "failed", SKIPPED: "skipped"})
        _feed(record, outcomes, collected=len(_suite(cut)))
        plugin = progress.NodeProgress(record, reports=True)
        plugin.pytest_runtest_logstart(STARTED)
        crash = SimpleNamespace(nodeid=STARTED, outcome="failed", when=cut.XDIST_CRASH_PHASE)
        plugin.pytest_runtest_logreport(crash)
        plugin.close()
        failures = f"FAILED {FAILED} - assert 0\nFAILED {STARTED}\n"
        return cut.Completed(1, f"..F.sF\n{SUMMARY_HEADER}\n{failures}2 failed, 5 passed\n")

    return respond


def test_a_run_a_crashed_worker_ended_fails_its_step_and_the_rerun_runs_what_it_left(
    cut: ModuleType, tmp_path: Path
) -> None:
    root = _repo(cut, tmp_path / "repo")
    runner = FakeRunner(cut, root, {"pytest": _crash_ended(cut, root)})
    selector = Selector({IMPACT_BASE: _selection(cut, full=FULL_REASON)})

    code, summary = _run_cut(cut, root, runner=runner, selector=selector)

    assert code == 1 and summary["failed_step"] == "host_tests", summary["reason"]
    # Never green on the serial rerun, which would pass both failed nodes: the record holds
    # the crashed worker's node unfinished, and its count of what the run collected shows
    # LATER's, which no line names, never started.
    # NF-2026-03403: the step goes on once by itself with what the first run passed; this
    # response crashes the second run as well, so the step fails with no third run.
    assert len(runner.argv_of("pytest")) == 2
    assert (
        f"but 3 of the {len(_suite(cut))} node(s) the run collected have no finished outcome "
        f"in {HOST_RECORD} (1 on a worker that crashed, 2 never started); a rerun of this "
        f"version runs them again: {STARTED}"
    ) in summary["reason"]
    # No verdict, so no resume record entry: the rerun resumes from the progress record.
    assert not (root / SCRATCH / cut.RESUME_RECORD).exists()
    _release_files(root)  # the recovery line's checkout of what the bump rewrote
    runner = FakeRunner(cut, root)
    selector = Selector({IMPACT_BASE: _selection(cut, full=FULL_REASON), SINCE: _selection(cut)})

    code, summary = _run_cut(cut, root, runner=runner, selector=selector)

    assert code == 0, summary["reason"]
    assert summary["test_selection"]["fallback_reason"] == (
        f"{NORMAL};host_tests_progress_resumed:since:{SINCE[:12]}:passed:2"
    )
    # It runs every node the record does not hold as passed: the failed and the skipped one,
    # the crashed worker's, LATER's that never started, and what changed since its commit.
    assert _collected(root) == sorted(set(_suite(cut)) - set(PASSED))


def test_a_carried_node_is_one_no_target_selects(cut: ModuleType) -> None:
    targets = ["tests/test_a.py", "tests/sub", "tests/test_b.py::test_y", "tests/test_c.py::TestK"]
    nodes = [
        "tests/test_a.py::test_x",  # in a file a target names
        "tests/sub/test_s.py::test_s[1]",  # under a directory a target names
        "tests/test_b.py::test_y",  # a node a target names
        "tests/test_b.py::test_y[a::b]",  # a parametrization of it, "::" in its id
        "tests/test_b.py::test_yy",  # a longer name
        "tests/test_c.py::TestK::test_m",  # nested in a class a target names
        "tests/test_c.py::TestKK::test_m",  # in another class
        "tests/subway/test_w.py::test_w",  # in a directory sharing a target's prefix
    ]

    assert cut._unselected(nodes, targets) == [
        "tests/test_b.py::test_yy",
        "tests/test_c.py::TestKK::test_m",
        "tests/subway/test_w.py::test_w",
    ]


# -- a stall names the nodes still running ----------------------------------------------------


def test_a_stalled_run_names_the_nodes_its_record_holds_as_started_and_not_finished(
    cut: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(cut, "STALL_BUDGET_SECONDS", 3.0)
    monkeypatch.setattr(cut, "STALL_POLL_SECONDS", 0.1)
    record = tmp_path / "progress.jsonl"
    progress.write_header(record, {"passed": []}, "digest")
    _feed(record, {PASSED[0]: "passed", STARTED: None, IMPACT_NODE: None})
    basetemp = tmp_path / "b"
    basetemp.mkdir()
    # Says it is ready, then prints nothing and touches nothing, as a suite whose tests hang.
    script = "import time; print('ready', flush=True); time.sleep(60)"
    argv = [sys.executable, "-c", script, f"--basetemp={basetemp}", f"{progress.OPTION}={record}"]

    done = cut.run_subprocess(argv, cwd=tmp_path, env=dict(os.environ))

    assert done.returncode == -1, done.output
    line = done.stderr.splitlines()[-1]
    # NF-2026-01097's wording of what a stall lacked, which this change keeps.
    assert line.startswith("stalled ") and "(no new output, no new test directory)" in line, line
    # The nodes started and not finished, in the order they started, not the basetemp.
    assert line.endswith(f"; in flight: {STARTED}, {IMPACT_NODE}"), line
    assert "last touched" not in line


def test_a_wsl_run_names_its_record_by_its_mnt_path_and_this_host_reads_it_there(
    cut: ModuleType, tmp_path: Path
) -> None:
    record = tmp_path / WSL_RECORD
    record.parent.mkdir(parents=True)
    progress.write_header(record, {"passed": []}, "digest")
    _feed(record, {PASSED[0]: "passed", STARTED: None})
    inner = [
        "env",
        "python3",
        "-m",
        "pytest",
        f"{progress.OPTION}={LINUX_ROOT}/{WSL_RECORD}",
        "--basetemp=/tmp/b",
        "tests",
    ]
    script = cut._wsl_guarded_script(PurePosixPath("/tmp/tree"), inner)
    argv = ["C:\\Windows\\System32\\wsl.exe", "-e", "sh", "-c", script]

    assert cut._in_flight(argv, tmp_path) == [STARTED]
    assert cut._stall_line(1200.0, None, "/tmp/b", "process tree ended", [STARTED]) == (
        "stalled 1200 s (no new output; the WSL basetemp /tmp/b is not visible from this "
        f"host), process tree ended; in flight: {STARTED}"
    )
    # A run naming no record, or a record that cannot be read whole, names nothing.
    assert cut._in_flight(["python", "-m", "pytest", "--basetemp=b"], tmp_path) == []
    record.write_bytes(b"not a record\n")
    assert cut._in_flight(argv, tmp_path) == []


# -- every other run streams to an in-flight record of its own ---------------------------------


def _plugin_and_record(command: Sequence[str]) -> list[str]:
    """The tokens after -n that load the progress plugin and name the record it streams to."""

    tokens = list(command)
    plugin = tokens.index("-p", tokens.index("-n"))
    return tokens[plugin : plugin + 3]


def _stalled(
    cut: ModuleType, root: Path, basetemp: Path, outcomes: dict[str, str | None]
) -> Callable[[tuple[str, ...]], Any]:
    """A suite run the real stall guard ends: it streams ``outcomes`` to the record the run
    names, then hangs, printing and touching nothing more, where the guard finds it."""

    def respond(call: tuple[str, ...]) -> Any:
        _feed(_record_path(root, call), outcomes)
        (named,) = [token for token in call if token.startswith(f"{progress.OPTION}=")]
        basetemp.mkdir(parents=True, exist_ok=True)
        script = "import time; print('ready', flush=True); time.sleep(60)"
        argv = [sys.executable, "-c", script, f"--basetemp={basetemp}", named]
        return cut.run_subprocess(argv, cwd=root, env=dict(os.environ))

    return respond


def test_a_narrowed_run_and_each_serial_rerun_stream_to_in_flight_records_of_their_own(
    cut: ModuleType, tmp_path: Path
) -> None:
    root = _repo(cut, tmp_path / "repo")
    failure = cut.Completed(1, f"{SUMMARY_HEADER}\nFAILED {IMPACT_NODE} - assert 0\n1 failed\n")
    runner = FakeRunner(cut, root, {"pytest": _in_turn(failure), "wsl pytest": _in_turn(failure)})
    selector = Selector({IMPACT_BASE: _selection(cut)})

    code, summary = _run_cut(cut, root, runner=runner, selector=selector)

    assert code == 0, summary["reason"]
    assert summary["test_selection"]["lane"] == "impact_map"
    host_calls = runner.argv_of("pytest")
    wsl_calls = runner.argv_of("wsl pytest")
    narrowed, rerun = host_calls
    assert "tests" not in _after_basetemp(narrowed) and _after_basetemp(rerun) == [IMPACT_NODE]
    # The narrowed host run and its serial rerun each load the plugin, after -n, naming a
    # record of their own, never the progress record a later rerun carries from.
    assert _plugin_and_record(narrowed) == [
        "-p",
        progress.__name__,
        f"{progress.OPTION}={root / HOST_IN_FLIGHT}",
    ]
    assert _plugin_and_record(rerun) == [
        "-p",
        progress.__name__,
        f"{progress.OPTION}={root / HOST_RERUN_IN_FLIGHT}",
    ]
    assert cut.TEST_IMPACT_RECORDER_PLUGIN not in (*narrowed, *rerun)
    # So do the WSL suite's, by the path WSL names the scratch directory with (_wsl_scratch).
    suite, wsl_rerun = (_guarded(call)[1] for call in wsl_calls)
    assert _plugin_and_record(suite) == [
        "-p",
        progress.__name__,
        f"{progress.OPTION}={LINUX_ROOT}/{WSL_IN_FLIGHT}",
    ]
    assert _plugin_and_record(wsl_rerun) == [
        "-p",
        progress.__name__,
        f"{progress.OPTION}={LINUX_ROOT}/{WSL_RERUN_IN_FLIGHT}",
    ]
    # No suite ran whole, so no progress record was started.
    assert not (root / HOST_RECORD).exists() and not (root / WSL_RECORD).exists()
    in_flight = (HOST_IN_FLIGHT, HOST_RERUN_IN_FLIGHT, WSL_IN_FLIGHT, WSL_RERUN_IN_FLIGHT)
    # The cut started each in-flight record afresh, with a header that carries nothing ...
    for relative in in_flight:
        record, why = progress.read_record(root / relative)
        assert why == "" and record is not None, relative
        assert record.carried == () and record.outcomes == {} and record.in_flight == ()
    # ... and what its run leaves running there is what a stall of that run names, a WSL
    # run's read here by its /mnt/ path.
    for call, relative, node in zip(
        (*host_calls, *wsl_calls), in_flight, (IMPACT_NODE, STARTED, FAILED, SKIPPED)
    ):
        _feed(root / relative, {PASSED[0]: "passed", node: None})
        assert cut._in_flight(call, root) == [node], relative


def test_a_stalled_narrowed_run_names_its_own_in_flight_node_and_leaves_the_record_to_carry(
    cut: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _repo(cut, tmp_path / "repo")
    # A whole-suite run killed mid-run: its record holds PASSED as passed, STARTED running.
    _killed_host_cut(cut, root)
    whole = (root / HOST_RECORD).read_bytes()
    monkeypatch.setattr(cut, "STALL_BUDGET_SECONDS", 2.0)
    monkeypatch.setattr(cut, "STALL_POLL_SECONDS", 0.1)
    stalled = _stalled(cut, root, tmp_path / "b", {PASSED[0]: "passed", IMPACT_NODE: None})
    runner = FakeRunner(cut, root, {"pytest": stalled})
    selector = Selector({IMPACT_BASE: _selection(cut)})

    code, summary = _run_cut(cut, root, runner=runner, selector=selector)

    assert code == 1 and summary["failed_step"] == "host_tests", summary["reason"]
    assert summary["test_selection"]["lane"] == "impact_map"
    (narrowed,) = runner.argv_of("pytest")
    assert _record_path(root, narrowed) == root / HOST_IN_FLIGHT
    # The real stall guard named the node the narrowed run's own record holds as running,
    # not the one the whole-suite record holds, nor what the basetemp last saw touched.
    reason = summary["reason"]
    assert reason.startswith("pytest exited -1: stalled "), reason
    assert "(no new output, no new test directory)" in reason, reason
    assert f"; in flight: {IMPACT_NODE} (log " in reason, reason
    assert STARTED not in reason and "last touched" not in reason, reason
    # The whole-suite record is byte for byte what the killed whole-suite run left there.
    assert (root / HOST_RECORD).read_bytes() == whole
    _release_files(root)  # the recovery line's checkout of what the bump rewrote
    # So a rerun whose normal selection is the whole suite still resumes from it.
    runner = FakeRunner(cut, root)
    selector = Selector({IMPACT_BASE: _selection(cut, full=FULL_REASON), SINCE: _selection(cut)})

    code, summary = _run_cut(cut, root, runner=runner, selector=selector)

    assert code == 0, summary["reason"]
    assert summary["test_selection"]["fallback_reason"] == (
        f"{NORMAL};host_tests_progress_resumed:since:{SINCE[:12]}:passed:2"
    )
    (argv,) = runner.argv_of("pytest")
    assert f"{progress.OPTION}={root / HOST_RECORD}" in argv
    assert _collected(root) == sorted(set(_suite(cut)) - set(PASSED))
