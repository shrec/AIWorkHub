"""scripts/release_cut.py: one ordered release cut, driven through an injected runner.

No test here runs npm, WSL or a real pytest suite: every command the cut issues
goes to a FakeRunner that records it and answers from a script. The
release-metadata steps (version, changelog, readme, bump, metadata_check) run
for real against a minimal repository under tmp_path, and one test drives the
real runner's git against a throwaway repository there as well.
"""

from __future__ import annotations

import importlib.util
import io
import json
import os
import shlex
import shutil
import sys
import threading
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from types import SimpleNamespace
from typing import Any, Sequence

import pytest


ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location(
    "aiworkhub_release_cut", ROOT / "scripts" / "release_cut.py"
)
assert SPEC is not None and SPEC.loader is not None
release_cut = importlib.util.module_from_spec(SPEC)
# Its dataclasses resolve their string annotations through sys.modules.
sys.modules[SPEC.name] = release_cut
SPEC.loader.exec_module(release_cut)
release_metadata = release_cut.release_metadata
Completed = release_cut.Completed

CURRENT = "0.12.99"
VERSION = "0.13.0"
TAG = f"v{VERSION}"
VSIX = f"vscode-extension/dist/aiworkhub-{VERSION}.vsix"
SUMMARY_HEADER = "=========================== short test summary info ============================"
# What the fake wslpath answers: the repository root as WSL mounts it.
LINUX_ROOT = "/mnt/z/repo"
LINUX_SCRATCH = f"{LINUX_ROOT}/.scratch/release/{VERSION}"
WSL_BASETEMP = f"/tmp/aiworkhub-release-{VERSION}"
# Where WSL extracts HEAD and runs the suite: on the Linux filesystem, beside the basetemp.
WSL_TREE = f"/tmp/aiworkhub-release-{VERSION}-tree"
# The per-test limit every host and WSL suite run passes (release_cut.PYTEST_TIMEOUT_SECONDS).
PYTEST_TIMEOUT = "--timeout=600"
# What every suite run passes right after it (release_cut.PYTEST_HANG_OPTIONS, NF-2026-01097):
# faulthandler dumps every thread and ends the worker of a test still running a minute past
# that limit, and exits even where pytest-timeout's thread method never fires.
HANG_OPTIONS = (
    "-o",
    f"faulthandler_timeout={release_cut.PYTEST_TIMEOUT_SECONDS + 60}",
    "-o",
    "faulthandler_exit_on_timeout=true",
)
HANG = " ".join(HANG_OPTIONS)
# What every suite run passes right after its xdist worker count (release_cut.
# XDIST_NO_RESTART_OPTION, NF-2026-01147): a crashed worker ends the run, never replaced.
NO_RESTART = "--max-worker-restart=0"
# The plugin only the whole-suite host run loads (release_cut.TEST_IMPACT_RECORDER_PLUGIN).
RECORDER_PLUGIN = "aiworkhub.test_impact_recorder"
# The plugin every suite run loads, on the host and in WSL, and the option naming the record
# it streams to (release_cut.NODE_PROGRESS_PLUGIN and NODE_PROGRESS_OPTION, NF-2026-01131).
PROGRESS_PLUGIN = "aiworkhub.release_node_progress"
PROGRESS_OPTION = "--release-node-progress"
# What the wsl preflight imports with the WSL interpreter: xdist for -n and
# pytest_timeout for --timeout.
WSL_IMPORT_PROBE = "import pytest, xdist, pytest_timeout"
# A venv interpreter inside WSL, which --wsl-python names when pytest and xdist live there.
WSL_VENV_PYTHON = "/root/aiwh-ci-venv/bin/python"
RELEASE_SHA = "0123456789abcdef0123456789abcdef01234567"
BUMPED = [release_metadata.CANONICAL_VERSION_FILE, *release_metadata.PROJECTION_FILES]
# NF-2026-02900: what every WSL suite run starts with, before its own env and pytest;
# tests/test_release_wsl_real_cli_nf02900.py asserts what it holds.
WSL_SHIMS = release_cut._wsl_shimmed(
    PurePosixPath(f"{WSL_BASETEMP}-shims"), release_cut._wsl_shim_names(), []
)

STEP_ORDER = [
    "version",
    "changelog",
    "readme",
    "worktree",
    "branch",
    "tag_free",
    "gh",  # NF-2026-03197: with --push, gh is logged in before any suite runs
    "wsl",
    "first_contact",
    "store_snapshot",
    "private_names",
    "bump",
    "metadata_check",
    "host_tests",
    "package",
    "commit",
    "wsl_tests",
    "first_contact_replay",
    "receipt",
    "store_check",
    "push",  # NF-2026-03197: main alone; the tag waits for its green CI
    "ci-watch",
    "tag",
    "push-tag",
    "release-watch",
]
PREFLIGHT = STEP_ORDER[: STEP_ORDER.index("bump")]
CUT = STEP_ORDER[len(PREFLIGHT) :]
# The fixture repositories carry no private-name list (NF-2026-02512), so that preflight
# step reports skipped, never ok, and is not among the completed steps.
NO_LIST_STEP = "private_names"
# Nor do they carry first-contact baselines (NF-2026-03112): both its steps are skipped as well.
NO_BASELINE_STEP = "first_contact"
NO_BASELINE_REPLAY_STEP = "first_contact_replay"  # NF-2026-03138
SKIPPED_IN_A_FIXTURE = (NO_LIST_STEP, NO_BASELINE_STEP, NO_BASELINE_REPLAY_STEP)
# NF-2026-03197: the steps only --push runs; without it each one is a named skip.
PUSH_ONLY = ("gh", "push", "ci-watch", "push-tag", "release-watch")


def _skipped(push: bool) -> tuple[str, ...]:
    return SKIPPED_IN_A_FIXTURE if push else (*SKIPPED_IN_A_FIXTURE, *PUSH_ONLY)


def _passed(steps: Sequence[str], *, push: bool = True) -> dict[str, str]:
    """The status of each of ``steps`` in a cut that passed them all, with --push or not."""

    return {name: "skipped" if name in _skipped(push) else "ok" for name in steps}


def _completed(steps: Sequence[str], *, push: bool = True) -> list[str]:
    return [name for name in steps if name not in _skipped(push)]
# Every command of a full cut, in order (see ``label``).
FULL_CUT = [
    "git status",
    "git symbolic-ref",
    "git rev-parse",
    "git ls-remote",  # tag_free: no tag VERSION on origin either (NF-2026-03197)
    "gh auth status",  # gh: with --push the tag waits for the CI gh reads (NF-2026-03197)
    "wsl python3",
    "wsl wslpath",  # the preflight's own translation of the scratch directory
    "git describe",  # private_names: the tag the key-shape scan starts from (NF-2026-03158)
    "git rev-parse HEAD",  # the commit host_tests starts on (NF-2026-03054)
    "git describe",  # the last release tag the test-impact selection starts from
    "pytest",
    "git rev-parse HEAD",  # the package step's check that HEAD is still that commit
    "npm package",
    "git rev-parse HEAD",  # the commit step's check, before the release commit
    "git commit",
    "git rev-parse HEAD",
    "wsl wslpath",
    "wsl rm",
    "git archive",
    "wsl mkdir",
    "wsl tar",
    "wsl git",  # the WSL tree's git init, add and commit (_commit_wsl_tree)
    "wsl git",
    "wsl git",
    "wsl pytest",
    "wsl rm",
    "receipt record",
    "git rev-parse HEAD",  # push: main still names the release commit
    "git push",  # push: main alone; ci-watch then reads its CI through the injected collector
    "git rev-parse HEAD",  # the tag step's check (NF-2026-02865), once that CI is green
    "git rev-parse",  # the tag step: which commit tag VERSION names, if any (NF-2026-03197)
    "git tag",
    "git push",  # push-tag: the tag alone
    "gh release view",  # release-watch: the pushed tag's Release (NF-2026-03219)
]
# The commands of a cut without --push: no gh read, no push, no Release (NF-2026-03197).
LOCAL_CUT = [
    name for name in FULL_CUT if name not in ("gh auth status", "git push", "gh release view")
]
del LOCAL_CUT[LOCAL_CUT.index("receipt record") + 1]  # the HEAD read of the push step
# The commands of a cut that stopped before private_names (wsl, first_contact, store_snapshot).
READ_ONLY_BEFORE_PRIVATE_NAMES = [
    "git status",
    "git symbolic-ref",
    "git rev-parse",
    "git ls-remote",
    "wsl python3",
    "wsl wslpath",
]
READ_ONLY = [
    *READ_ONLY_BEFORE_PRIVATE_NAMES,
    "git describe",  # private_names: the tag the key-shape scan starts from (NF-2026-03158)
]


def _with_key_scan(labels: Sequence[str]) -> list[str]:
    """``labels`` of a cut whose first ``git describe`` answered a tag: private_names then
    scans the commits since it with one ``git log`` (NF-2026-03158)."""

    out = list(labels)
    out.insert(out.index("git describe") + 1, "git log")
    return out


def _with_gh(labels: Sequence[str]) -> list[str]:
    """``labels`` of a cut with --push that stopped in the preflight: the gh step's read."""

    out = list(labels)
    out.insert(out.index("git ls-remote") + 1, "gh auth status")
    return out


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="")


def _repo(root: Path, *, current: str = CURRENT, version: str = VERSION) -> Path:
    """A repository whose projections carry ``current`` and whose documents name ``version``."""

    files = {
        "src/aiworkhub/_version.py": f'__version__ = "{current}"\n',
        "vscode-extension/package.json": json.dumps(
            {"name": "aiworkhub", "version": current}, indent=2
        )
        + "\n",
        "vscode-extension/package-lock.json": json.dumps(
            {
                "name": "aiworkhub",
                "version": current,
                "packages": {"": {"name": "aiworkhub", "version": current}},
            },
            indent=2,
        )
        + "\n",
        "vscode-extension/extension.js": f'const EXPECTED_MCP_PACKAGE_VERSION = "{current}";\n',
        "server.json": json.dumps(
            {
                "name": "io.github.shrec/aiworkhub",
                "version": current,
                "packages": [
                    {"registryType": "pypi", "identifier": "aiworkhub", "version": current}
                ],
            },
            indent=2,
        )
        + "\n",
        "CHANGELOG.md": (
            f"# Changelog\n\n## [{version}] - 2026-11-07\n\n- One release cut script.\n\n"
            f"## [{current}] - 2026-11-06\n\n- Older.\n"
        ),
        "vscode-extension/CHANGELOG.md": (
            f"# Changelog\n\n## {version} — 2026-11-07\n\n- One release cut script.\n"
        ),
        "README.md": f"# AIWorkHub\n\n## What's new in {version} — 2026-11-07\n\n- Cut script.\n",
        "vscode-extension/README.md": (
            f"# AIWorkHub\n\n## What's new in {version} — 2026-11-07\n\n- Cut script.\n"
        ),
    }
    for relative, text in files.items():
        _write(root / relative, text)
    return root


@dataclass(frozen=True)
class Call:
    argv: tuple[str, ...]
    cwd: Path
    env: dict[str, str] | None
    timeout: float | None


def label(argv: Sequence[str]) -> str:
    """A short stable name for one command, so an expected order reads at a glance."""

    argv = list(argv)
    if argv[0] == "git":
        if argv[1] == "rev-parse" and argv[-1] == "HEAD":
            return "git rev-parse HEAD"
        return f"git {argv[1]}"
    if argv[0] == "wsl":
        # A guarded command is named by what it execs once inside its directory.
        inner = _guarded(argv)[1] if argv[1:3] == ["-e", "sh"] else argv[argv.index("-e") + 1 :]
        return "wsl pytest" if "pytest" in inner else f"wsl {inner[0]}"
    if argv[0] == "npm":
        return "npm package"
    if argv[0] == "gh":  # the gh step's auth status, release-watch's read of the Release
        return f"gh {argv[1]} {argv[2]}"
    if argv[1:3] == ["-m", "pytest"]:
        return "pytest"
    if len(argv) > 2 and argv[1] == release_cut.FIRST_CONTACT_SCRIPT:
        return "first_contact"
    if len(argv) > 2 and argv[1] == "scripts/release_receipt.py":
        return f"receipt {argv[2]}"
    raise AssertionError(f"the cut ran an unexpected command: {argv}")


def _guarded(argv: Sequence[str]) -> tuple[str, list[str]]:
    """The directory and the command of one ``sh -c 'cd -- DIR || exit 97; exec CMD'`` call."""

    assert len(argv) == 5 and list(argv[:4]) == ["wsl", "-e", "sh", "-c"], argv
    guard, separator, command = argv[4].partition(" || exit 97; exec ")
    assert separator and guard.startswith("cd -- "), argv[4]
    (directory,) = shlex.split(guard[len("cd -- ") :])
    return directory, shlex.split(command)


def count_what_it_streamed(root: Path, argv: Sequence[str], done: Any) -> None:
    """NF-2026-01147: the collected line of a fake suite run that exited 0 or 1.

    A real run's plugin writes one before any node starts. No fake answer streams a node
    to the record the run names, so the line counts none, as many as it streamed; a record
    that already holds a collected line or a node keeps what it holds. ``root`` is the
    repository the fake wslpath mounts at LINUX_ROOT. The fake runners of the nf00976,
    nf01132 and nf02194 modules import this one; nf01131 keeps its own equivalent.
    """

    if done.returncode not in release_cut.PYTEST_VERDICT_EXITS:
        return
    tokens = list(argv)
    if tokens[0] == "wsl":
        guarded = tokens[1:3] == ["-e", "sh"]
        tokens = _guarded(argv)[1] if guarded else tokens[tokens.index("-e") + 1 :]
    prefix = f"{PROGRESS_OPTION}="
    named = [token[len(prefix) :] for token in tokens if token.startswith(prefix)]
    if not named:
        return
    (value,) = named
    if argv[0] != "wsl":
        path = Path(value)
    elif value.startswith(f"{LINUX_ROOT}/"):
        path = root / PurePosixPath(value).relative_to(LINUX_ROOT)
    else:
        return
    progress = release_cut._node_progress()
    record, _ = progress.read_record(path)
    if record is None or record.collected is not None or record.outcomes or record.in_flight:
        return
    plugin = progress.NodeProgress(path, reports=True)
    plugin.pytest_collection_finish(SimpleNamespace(items=[]))
    plugin.close()


class FakeRunner:
    """Records every command; answers from ``responses`` (by label) or a passing default.

    A response may be a callable of the ``Call``: what it returns answers the
    command, and None leaves the answer to the passing default. A suite run that
    exits 0 or 1 leaves its record the collected line (count_what_it_streamed).
    """

    def __init__(self, root: Path, responses: dict[str, Any] | None = None) -> None:
        self.root = root
        self.responses = dict(responses or {})
        self.calls: list[Call] = []

    def __call__(
        self,
        argv: Sequence[str],
        *,
        cwd: Path,
        env: Any = None,
        timeout: float | None = None,
    ) -> Any:
        call = Call(tuple(argv), cwd, None if env is None else dict(env), timeout)
        self.calls.append(call)
        name = label(call.argv)
        response = self.responses.get(name)
        if callable(response):
            response = response(call)
        done = response if response is not None else self._passing(name, call)
        if name in ("pytest", "wsl pytest"):
            count_what_it_streamed(self.root, call.argv, done)
        return done

    def _passing(self, name: str, call: Call) -> Any:
        if name == "git symbolic-ref":
            return Completed(0, "main\n")
        if name == "git rev-parse":
            return Completed(1)  # --verify of an absent tag
        if name == "git rev-parse HEAD":
            return Completed(0, f"{RELEASE_SHA}\n")
        if name == "wsl wslpath":
            windows = Path(call.argv[-1])
            return Completed(0, f"{LINUX_ROOT}/{windows.relative_to(self.root).as_posix()}\n")
        if name == "git archive":
            output = next(token for token in call.argv if token.startswith("--output="))
            Path(output.split("=", 1)[1]).write_bytes(b"tar")
            return Completed(0)
        if name == "npm package":
            _write(self.root / VSIX, "vsix")
            return Completed(0)
        if name in ("pytest", "wsl pytest"):
            return Completed(0, "........\n12 passed in 1.00s\n")
        if name == "gh release view":
            return Completed(0, "false\n")  # the Release exists and is not a draft
        return Completed(0)

    @property
    def labels(self) -> list[str]:
        return [label(call.argv) for call in self.calls]

    def argv_of(self, name: str) -> list[tuple[str, ...]]:
        return [call.argv for call in self.calls if label(call.argv) == name]


def green_ci(ref: str) -> dict[str, Any]:
    """NF-2026-03219: what the ci-watch step's collector answers for a settled green run."""

    runs = [{"workflow": "CI", "status": "completed", "conclusion": "success", "url": ""}]
    return {"state": "green", "sha": ref, "runs": runs, "failures": []}


def _cut(
    root: Path,
    *args: str,
    version: str = VERSION,
    runner: FakeRunner | None = None,
    cpu_count: int | None = 16,
    windows: bool = True,
    selector: Any = None,
    rmtree: Any = shutil.rmtree,
    ci_collector: Any = green_ci,
) -> tuple[int, dict[str, Any], list[str], FakeRunner]:
    runner = runner if runner is not None else FakeRunner(root)
    lines: list[str] = []
    host = release_cut.Host(
        root=root,
        runner=runner,
        python="python",
        cpu_count=cpu_count,
        env={"PATH": "fake-bin"},
        is_windows=windows,
        out=lines.append,
        impact_selector=selector,
        rmtree=rmtree,
        # No cut test reaches GitHub or waits: the collector answers, and a sleep is a no-op.
        ci_collector=ci_collector,
        sleep=lambda _seconds: None,
    )
    code = release_cut.main([version, *args], host=host)
    return code, json.loads(lines[-1]), lines, runner


def _statuses(summary: dict[str, Any]) -> dict[str, str]:
    return {step["name"]: step["status"] for step in summary["steps"]}


def _status(*entries: str) -> Any:
    return Completed(0, "".join(f"{entry}\0" for entry in entries))


def _on_call(number: int, response: Any) -> Any:
    """A response that answers only the ``number``-th call of its label (1-based)."""

    seen = 0

    def respond(_call: Call) -> Any:
        nonlocal seen
        seen += 1
        return response if seen == number else None  # None: the passing default

    return respond


# -- step order ------------------------------------------------------------


def test_a_cut_runs_every_step_in_order_through_the_injected_runner(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    code, summary, lines, runner = _cut(root, "--push")

    assert code == 0, summary["reason"]
    assert runner.labels == FULL_CUT
    assert [step["name"] for step in summary["steps"]] == STEP_ORDER
    assert _statuses(summary) == _passed(STEP_ORDER)
    assert summary["ok"] is True and summary["failed_step"] is None
    assert summary["current_version"] == CURRENT and summary["tag"] == TAG
    assert summary["completed_steps"] == _completed(STEP_ORDER) and summary["recovery"] is None
    assert all(call.cwd == root for call in runner.calls)
    # The bump ran for real: the canonical version and every projection moved.
    assert release_metadata.canonical_version(root) == VERSION
    assert set(release_metadata.projected_versions(root).values()) == {VERSION}
    # The summary is one JSON line, and it is the last line.
    assert lines[-1] == json.dumps(summary, sort_keys=True)


@pytest.mark.parametrize(
    ("failing", "response", "step"),
    [
        ("git symbolic-ref", Completed(0, "feature/x\n"), "branch"),
        ("git symbolic-ref", Completed(1), "branch"),
        ("git rev-parse", Completed(0, "0123abcd\n"), "tag_free"),
        ("wsl python3", Completed(1, "", "ModuleNotFoundError: No module named 'xdist'\n"), "wsl"),
        (
            "pytest",
            Completed(
                1,
                f"..F.\n{SUMMARY_HEADER}\nFAILED tests/test_a.py::test_x - assert 0\n"
                "1 failed, 11 passed in 1.00s\n",
            ),
            "host_tests",
        ),
        ("npm package", Completed(1, "", "vsce: packaging failed\n"), "package"),
        ("npm package", Completed(0), "package"),
        ("git commit", Completed(1, "", "error: pathspec did not match\n"), "commit"),
        ("git rev-parse HEAD", Completed(128, "", "fatal: bad object HEAD\n"), "commit"),
        # The wsl preflight translates the scratch directory first, before any commit.
        ("wsl wslpath", Completed(1, "", "wslpath: Z:\\repo: Invalid argument\n"), "wsl"),
        ("wsl rm", Completed(97, "", f"sh: 1: cd: can't cd to {LINUX_SCRATCH}\n"), "wsl_tests"),
        ("git archive", Completed(128, "", "fatal: not a valid object name\n"), "wsl_tests"),
        ("receipt record", Completed(2, "", '{"error": "vsix not found"}\n'), "receipt"),
        ("git tag", Completed(128, "", "fatal: tag 'v0.13.0' already exists\n"), "tag"),
        ("git push", Completed(1, "", "! [rejected] main -> main (fetch first)\n"), "push"),
    ],
)
def test_the_first_failing_step_stops_the_cut_and_the_summary_names_it(
    tmp_path: Path, failing: str, response: Any, step: str
) -> None:
    root = _repo(tmp_path)
    runner = FakeRunner(root)
    anchor = 0
    if failing == "git rev-parse HEAD":
        # Every HEAD read of the cut answers (NF-2026-03054 added the reads before
        # host_tests, the package and the commit); only the one after the commit fails.
        anchor = FULL_CUT.index("git commit")

        def after_commit(_call: Call) -> Any:
            return response if "git commit" in runner.labels else None

        runner.responses[failing] = after_commit
    else:
        runner.responses[failing] = response
    code, summary, lines, _ = _cut(root, "--push", runner=runner)

    assert code == 1
    assert summary["ok"] is False and summary["failed_step"] == step
    statuses = _statuses(summary)
    index = STEP_ORDER.index(step)
    assert {name: statuses[name] for name in STEP_ORDER[:index]} == _passed(STEP_ORDER[:index])
    assert statuses[step] == "failed"
    assert {statuses[name] for name in STEP_ORDER[index + 1 :]} <= {"not_run"}
    # Nothing ran after the failing command but the WSL tree's own cleanup and the one
    # serial rerun of a failed node.
    expected = FULL_CUT[: FULL_CUT.index(failing, anchor) + 1]
    if failing == "git archive":
        expected.append("wsl rm")
    if failing == "pytest":
        expected.append("pytest")
    assert runner.labels == expected
    reason = summary["reason"]
    assert reason and "\n" not in reason
    assert summary["completed_steps"] == _completed(STEP_ORDER[:index])
    # A failure in the cut also names what it already changed; a preflight one has nothing.
    recovery = summary["recovery"]
    assert (recovery is None) == (step in PREFLIGHT)
    tail = [f"FAILED  {step}: {reason}", *([] if recovery is None else [f"recovery: {recovery}"])]
    assert lines[-1 - len(tail) : -1] == tail


def test_an_in_process_step_failure_stops_the_cut_too(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    _write(root / "vscode-extension" / "extension.js", "// no runtime version literal\n")
    code, summary, _, runner = _cut(root, "--push")

    assert code == 1 and summary["failed_step"] == "bump"
    assert "extension runtime version projection" in summary["reason"]
    assert runner.labels == _with_gh(READ_ONLY)
    # The bump wrote some files before it failed, so the recovery line names them all.
    assert summary["recovery"].startswith(f"the bump may have rewritten {' '.join(BUMPED)}")


def test_a_failure_after_the_bump_names_what_changed_in_one_recovery_line(
    tmp_path: Path,
) -> None:
    root = _repo(tmp_path / "bumped")
    failing = Completed(1, f"{SUMMARY_HEADER}\nFAILED tests/test_a.py::test_x - assert 0\n")
    code, summary, lines, _ = _cut(root, runner=FakeRunner(root, {"pytest": failing}))

    assert code == 1 and summary["failed_step"] == "host_tests"
    before = STEP_ORDER[: STEP_ORDER.index("host_tests")]
    assert summary["completed_steps"] == _completed(before, push=False)
    assert "bump" in summary["completed_steps"]
    recovery = summary["recovery"]
    assert lines[-2] == f"recovery: {recovery}"
    assert recovery == (
        f"the bump rewrote {' '.join(BUMPED)}; a rerun must restore them first: "
        f"git checkout -- {' '.join(BUMPED)}"
    )

    root = _repo(tmp_path / "committed")
    runner = FakeRunner(root, {"receipt record": Completed(2, "", "vsix not found\n")})
    code, summary, _, _ = _cut(root, runner=runner)

    assert code == 1 and summary["failed_step"] == "receipt"
    assert "commit" in summary["completed_steps"]
    # NF-2026-03197: from the release commit on nothing is restored; the rerun of the same
    # command continues at the failed step, so the recovery line never resets that commit.
    assert f"release commit {RELEASE_SHA} carries {VERSION}" in summary["recovery"]
    assert "rerun the same command to continue at receipt" in summary["recovery"]
    assert "git reset" not in summary["recovery"]


@pytest.mark.parametrize(
    ("failing", "step", "flags"), [("git tag", "tag", ()), ("git push", "push", ("--push",))]
)
def test_a_failure_at_tag_or_push_is_continued_there_and_never_restores_the_release_ledger(
    tmp_path: Path, failing: str, step: str, flags: tuple[str, ...]
) -> None:
    root = _repo(tmp_path)
    # The ledger already holds two earlier built lines; the fake receipt appends this cut's
    # line, as release_receipt.py does.
    ledger = root / ".aiworkhub" / "releases.jsonl"
    seed = b'{"kind": "built", "version": "0.12.98"}\n{"kind": "built", "version": "0.12.99"}\n'
    ledger.parent.mkdir(parents=True, exist_ok=True)
    ledger.write_bytes(seed)

    def append_built_line(_call: Call) -> None:
        with ledger.open("ab") as handle:
            handle.write(b'{"kind": "built", "version": "0.13.0"}\n')

    runner = FakeRunner(
        root,
        {"receipt record": append_built_line, failing: Completed(1, "", "fatal: refused\n")},
    )

    code, summary, lines, _ = _cut(root, *flags, runner=runner)

    assert code == 1 and summary["failed_step"] == step
    assert "receipt" in summary["completed_steps"]
    recovery = summary["recovery"]
    assert lines[-2] == f"recovery: {recovery}"
    # The receipt appended this cut's built line after the seed the file held when it began.
    assert ledger.read_bytes().startswith(seed) and len(ledger.read_bytes()) > len(seed)
    # NF-2026-03197: the release commit and its built line stay; the rerun of the same
    # command continues at the failed step, so nothing is reset, checked out or truncated.
    assert "its built line is in .aiworkhub/releases.jsonl" in recovery
    assert f"rerun the same command to continue at {step}" in recovery
    for undo in ("git reset", "git checkout", "os.truncate"):
        assert undo not in recovery


# -- version rule -----------------------------------------------------------


def test_patch_99_rolls_over_to_the_next_minor_and_never_to_100() -> None:
    assert release_metadata.successor_version("0.12.99") == "0.13.0"
    assert release_metadata.successor_version("0.12.93") == "0.12.94"
    release_metadata.validate_successor("0.12.99", "0.13.0")
    release_metadata.validate_successor("0.12.93", "0.12.94")
    with pytest.raises(ValueError, match=r"patch 100 > 99.*0\.13\.0"):
        release_metadata.validate_successor("0.12.99", "0.12.100")
    for stale in ("0.12.99", "0.12.98", "0.11.5"):
        with pytest.raises(ValueError, match="not greater"):
            release_metadata.validate_successor("0.12.99", stale)
    for malformed in ("0.13", "v0.13.0", "0.13.0-rc1", "0.13.00", "../0.13.0"):
        with pytest.raises(ValueError, match="MAJOR.MINOR.PATCH"):
            release_metadata.validate_successor("0.12.99", malformed)


def test_the_cut_refuses_0_12_100_and_accepts_0_13_0(tmp_path: Path) -> None:
    refused = _repo(tmp_path / "refused", version="0.12.100")
    code, summary, _, runner = _cut(refused, version="0.12.100")
    assert code == 1 and summary["failed_step"] == "version"
    assert "0.13.0" in summary["reason"]
    assert runner.calls == []
    assert release_metadata.canonical_version(refused) == CURRENT

    accepted = _repo(tmp_path / "accepted")
    code, summary, _, _ = _cut(accepted)
    assert code == 0, summary["reason"]
    assert summary["steps"][0] == {"name": "version", "status": "ok", "detail": f"{CURRENT} -> {VERSION}"}


def test_bump_changes_only_the_version_literal_and_refuses_a_non_successor(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    canonical = root / "src" / "aiworkhub" / "_version.py"
    canonical.write_bytes(b'"""Version."""\r\n\r\n__version__ = "0.12.99"\r\n')

    result = release_metadata.bump(root, VERSION)

    assert result["ok"] is True, result["mismatches"]
    assert canonical.read_bytes() == b'"""Version."""\r\n\r\n__version__ = "0.13.0"\r\n'
    assert release_metadata.bump(root, VERSION)["ok"] is True  # NF-2026-02783: working version is a no-op
    with pytest.raises(ValueError, match="not greater"):
        release_metadata.bump(root, "0.12.99")
    assert canonical.read_bytes() == b'"""Version."""\r\n\r\n__version__ = "0.13.0"\r\n'


def test_release_metadata_has_a_bump_subcommand(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    root = _repo(tmp_path)
    assert release_metadata.main(["--root", str(root), "bump", VERSION]) == 0
    printed = json.loads(capsys.readouterr().out)
    assert printed["ok"] is True and printed["canonical_version"] == VERSION

    assert release_metadata.main(["--root", str(root), "bump", "0.13.100"]) == 2
    assert "patch 100" in json.loads(capsys.readouterr().out)["error"]


# -- release documents -------------------------------------------------------


NOTES_CHANGELOG = (
    f"# Changelog\n\n## [{VERSION}] - 2026-11-07\n\n### Highlights\n\n- One release cut script.\n\n"
    f"### Fixed\n\n- A thing.\n\n## [{CURRENT}] - 2026-11-06\n\n- Older.\n"
)
PROJECTED_README = (
    f"# AIWorkHub\n\n## What's new in {VERSION}\n\nHighlights since {CURRENT}:\n\n"
    "- One release cut script.\n"
)
PROJECTED_EXTENSION_CHANGELOG = (
    f"# Changelog\n\n## {VERSION} — 2026-11-07\n\n### Highlights\n\n- One release cut script.\n\n"
    f"### Fixed\n\n- A thing.\n\n## {CURRENT} — 2026-11-06\n\n- Older.\n"
)


def _with_highlights(root: Path) -> Path:
    """``root`` whose CHANGELOG.md section of VERSION has a ``### Highlights`` bullet."""

    _write(root / "CHANGELOG.md", NOTES_CHANGELOG)
    return root


@pytest.mark.parametrize("readme", ["README.md", "vscode-extension/README.md"])
def test_a_readme_with_two_whats_new_sections_is_refused(tmp_path: Path, readme: str) -> None:
    root = _with_highlights(_repo(tmp_path))
    path = root / readme
    _write(path, path.read_text(encoding="utf-8") + f"\n## What's new in {CURRENT}\n\n- Older.\n")

    code, summary, _, runner = _cut(root)

    assert code == 1 and summary["failed_step"] == "readme"
    assert readme in summary["reason"] and "more than one" in summary["reason"]
    assert runner.calls == []


SINGLE_WHATS_NEW_TEXTS = [
    f"# AIWorkHub\n\nWhat's new in {VERSION} is below.\n",
    f"# AIWorkHub\n\n## What's new in {CURRENT}\n\nWhat's new in {VERSION} soon.\n",
    f"# AIWorkHub\n\n## What's new in {VERSION}1\n",
]


@pytest.mark.parametrize("text", SINGLE_WHATS_NEW_TEXTS)
def test_a_readme_that_does_not_name_the_version_is_filled_by_the_projection(
    tmp_path: Path, text: str
) -> None:
    root = _with_highlights(_repo(tmp_path))
    _write(root / "README.md", text)

    code, summary, _, _ = _cut(root)

    assert code == 0, summary["reason"]
    assert (root / "README.md").read_text(encoding="utf-8").endswith(
        f"## What's new in {VERSION}\n\nHighlights since {CURRENT}:\n\n- One release cut script.\n"
    )


@pytest.mark.parametrize("text", SINGLE_WHATS_NEW_TEXTS)
def test_a_readme_gap_without_highlights_is_refused_with_the_projections_reason(
    tmp_path: Path, text: str
) -> None:
    root = _repo(tmp_path)
    _write(root / "README.md", text)

    code, summary, _, runner = _cut(root)

    assert code == 1 and summary["failed_step"] == "readme"
    assert summary["reason"].startswith("README.md: ") and "### Highlights" in summary["reason"]
    assert runner.calls == []
    assert (root / "README.md").read_text(encoding="utf-8") == text


def test_a_changelog_without_a_section_for_the_version_is_refused(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    _write(root / "CHANGELOG.md", f"# Changelog\n\n## [{CURRENT}] - 2026-11-06\n\n- Older.\n")

    code, summary, _, runner = _cut(root)

    assert code == 1 and summary["failed_step"] == "changelog"
    assert f"[{VERSION}]" in summary["reason"]
    assert runner.calls == []


def test_the_extension_changelog_must_name_the_version_or_be_projectable(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    _write(root / "vscode-extension" / "CHANGELOG.md", f"# Changelog\n\n## {CURRENT} — x\n")

    code, summary, _, runner = _cut(root)

    assert code == 1 and summary["failed_step"] == "changelog"
    assert summary["reason"].startswith("vscode-extension/CHANGELOG.md: ")
    assert "### Highlights" in summary["reason"]
    assert runner.calls == []


def test_a_cut_with_only_the_changelog_updated_projects_and_commits_all_four_documents(
    tmp_path: Path,
) -> None:
    # NF-2026-03222: the CHANGELOG.md section is the one hand-written release document.
    root = _with_highlights(_repo(tmp_path))
    _write(root / "README.md", f"# AIWorkHub\n\n## What's new in {CURRENT}\n\n- Older.\n")
    _write(
        root / "vscode-extension" / "README.md",
        f"# AIWorkHub\n\n## What's new in {CURRENT}\n\n- Older.\n",
    )
    _write(
        root / "vscode-extension" / "CHANGELOG.md",
        f"# Changelog\n\n## {CURRENT} — 2026-11-06\n\n- Older.\n",
    )
    runner = FakeRunner(root, {"git status": _status(" M CHANGELOG.md")})

    code, summary, _, _ = _cut(root, runner=runner)

    assert code == 0, summary["reason"]
    assert (root / "README.md").read_text(encoding="utf-8") == PROJECTED_README
    assert (root / "vscode-extension" / "README.md").read_text(encoding="utf-8") == PROJECTED_README
    assert (root / "vscode-extension" / "CHANGELOG.md").read_text(
        encoding="utf-8"
    ) == PROJECTED_EXTENSION_CHANGELOG
    (commit,) = runner.argv_of("git commit")
    assert set(release_metadata.RELEASE_DOCUMENTS) <= set(commit[5:])
    assert len(release_metadata.RELEASE_DOCUMENTS) == 4
    bump = next(step for step in summary["steps"] if step["name"] == "bump")
    assert "projected the CHANGELOG.md notes into" in bump["detail"]


def test_a_cut_without_highlights_in_the_changelog_refuses_a_document_it_cannot_fill(
    tmp_path: Path,
) -> None:
    root = _repo(tmp_path)
    _write(root / "vscode-extension" / "README.md", "# AIWorkHub\n")

    code, summary, _, runner = _cut(root)

    assert code == 1 and summary["failed_step"] == "readme"
    assert "vscode-extension/README.md: " in summary["reason"]
    assert "'### Highlights'" in summary["reason"]
    assert runner.calls == []


def test_the_dry_run_plan_of_the_bump_step_names_the_projection(tmp_path: Path) -> None:
    root = _with_highlights(_repo(tmp_path))

    code, summary, _, _ = _cut(root, "--dry-run")

    assert code == 0, summary["reason"]
    bump = next(step for step in summary["steps"] if step["name"] == "bump")
    assert bump["status"] == "planned" and "project_notes" in bump["detail"]
    assert (root / "README.md").read_text(encoding="utf-8") != PROJECTED_README


# -- WSL suite ----------------------------------------------------------------

WSL_FAILURE = Completed(
    1,
    "....F\n"
    "____ test_mode ____\n"
    "FAILED this line is captured test output, not the summary\n"
    f"{SUMMARY_HEADER}\n"
    "FAILED tests/test_posix_modes.py::test_mode[0o600 - owner] - AssertionError: 0o644\n"
    "1 failed, 4 passed in 1.00s\n",
)
WSL_NODE = "tests/test_posix_modes.py::test_mode[0o600 - owner]"


def test_a_wsl_failure_not_in_the_baseline_stops_the_cut(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    baseline = tmp_path / "wsl-baseline.txt"
    _write(baseline, "# known WSL failures\ntests/test_other.py::test_y\n")
    runner = FakeRunner(root, {"wsl pytest": WSL_FAILURE})

    code, summary, _, _ = _cut(root, "--push", "--wsl-baseline", str(baseline), runner=runner)

    assert code == 1 and summary["failed_step"] == "wsl_tests"
    assert f"1 WSL failure(s) not in the baseline: {WSL_NODE}" in summary["reason"]
    assert "this line is captured" not in summary["reason"]
    # The full run, the one serial rerun of the new node, and the WSL tree's own cleanup.
    assert runner.labels == [*FULL_CUT[: FULL_CUT.index("wsl pytest") + 1], "wsl pytest", "wsl rm"]
    assert (root / ".scratch" / "release" / VERSION / "wsl_tests.log").is_file()


def test_a_wsl_failure_listed_in_the_baseline_does_not_stop_the_cut(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    baseline = tmp_path / "wsl-baseline.txt"
    # A line pasted straight from pytest's short summary works as an entry.
    _write(baseline, f"FAILED {WSL_NODE} - AssertionError: 0o644\n")
    runner = FakeRunner(root, {"wsl pytest": WSL_FAILURE})

    code, summary, _, _ = _cut(root, "--push", "--wsl-baseline", str(baseline), runner=runner)

    assert code == 0, summary["reason"]
    wsl_tests = next(step for step in summary["steps"] if step["name"] == "wsl_tests")
    assert wsl_tests["status"] == "ok" and "each in the baseline" in wsl_tests["detail"]
    assert runner.labels == FULL_CUT


@pytest.mark.parametrize(
    "response",
    [
        Completed(1, "", "/usr/bin/python3: No module named pytest\n"),
        Completed(
            2,
            f"{SUMMARY_HEADER}\nERROR {WSL_NODE}\n!!! Interrupted: 1 error during collection !!!\n",
        ),
    ],
)
def test_a_wsl_run_without_a_baselined_verdict_fails_closed(tmp_path: Path, response: Any) -> None:
    root = _repo(tmp_path)
    baseline = tmp_path / "wsl-baseline.txt"
    _write(baseline, f"{WSL_NODE}\n")
    runner = FakeRunner(root, {"wsl pytest": response})

    code, summary, _, _ = _cut(root, "--wsl-baseline", str(baseline), runner=runner)

    assert code == 1 and summary["failed_step"] == "wsl_tests"


def test_the_wsl_suite_runs_on_a_git_archive_of_head_under_scratch_release(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    code, _, _, runner = _cut(root)
    assert code == 0
    scratch = root / ".scratch" / "release" / VERSION

    (archive,) = runner.argv_of("git archive")
    assert archive == ("git", "archive", "--format=tar", f"--output={scratch / 'head.tar'}", "HEAD")
    wsl_calls = [call for call in runner.calls if call.argv[0] == "wsl"]
    # The import check, wslpath twice (preflight, wsl_tests), rm, mkdir, tar, git init,
    # add and commit, pytest, rm.
    assert len(wsl_calls) == 11
    assert all(call.env is not None and call.env["MSYS_NO_PATHCONV"] == "1" for call in wsl_calls)
    (suite,) = runner.argv_of("wsl pytest")
    # NF-2026-02315: the suite runs in a tree on the Linux filesystem, not on the 9p /mnt/
    # mount where it sat in IO wait, and beside the basetemp pytest removes, not inside it.
    tree = _guarded(suite)[0]
    assert tree == WSL_TREE
    assert tree.startswith("/tmp/aiworkhub-release-") and not tree.startswith("/mnt/")
    assert not tree.startswith(f"{WSL_BASETEMP}/")
    # The archive commit is the release commit, and the host suite was over before.
    assert runner.labels.index("git commit") < runner.labels.index("git archive")
    assert runner.labels.index("pytest") < runner.labels.index("wsl pytest")
    # Only the read-only preflight check enters a directory with --cd: the root.
    (preflight,) = runner.argv_of("wsl python3")
    assert preflight[:3] == ("wsl", "--cd", str(root))


def test_every_wsl_tree_command_is_guarded_and_names_only_absolute_linux_paths(
    tmp_path: Path,
) -> None:
    root = _repo(tmp_path)
    code, summary, _, runner = _cut(root)
    assert code == 0, summary["reason"]

    # The scratch directory is translated through the injected runner: by the read-only
    # preflight, and again by wsl_tests once the release commit exists.
    translate = ("wsl", "-e", "wslpath", "-a", str(root / ".scratch" / "release" / VERSION))
    assert runner.argv_of("wsl wslpath") == [translate, translate]
    guarded = [call.argv for call in runner.calls if call.argv[:4] == ("wsl", "-e", "sh", "-c")]
    assert [label(argv) for argv in guarded] == [
        "wsl rm",
        "wsl mkdir",
        "wsl tar",
        "wsl git",
        "wsl git",
        "wsl git",
        "wsl pytest",
        "wsl rm",
    ]
    tree, archive = WSL_TREE, f"{LINUX_SCRATCH}/head.tar"
    assert guarded[0][4] == (
        f"cd -- {LINUX_SCRATCH} || exit 97; "
        f"exec rm -rf -- {tree} {archive} {WSL_BASETEMP} {WSL_BASETEMP}-shims"
    )
    assert _guarded(guarded[1]) == (LINUX_SCRATCH, ["mkdir", "--", tree])
    assert _guarded(guarded[2]) == (LINUX_SCRATCH, ["tar", "-xf", archive, "-C", tree])
    assert _guarded(guarded[3]) == (tree, ["git", "init", "-q"])
    assert _guarded(guarded[4]) == (
        tree,
        ["git", "-c", "user.name=release", "-c", "user.email=release@localhost", "add", "-A"],
    )
    assert _guarded(guarded[5]) == (
        tree,
        [
            "git",
            "-c",
            "user.name=release",
            "-c",
            "user.email=release@localhost",
            "commit",
            "-q",
            "-m",
            "release-tree",
        ],
    )
    assert _guarded(guarded[6])[0] == tree
    assert guarded[7] == guarded[0]


@pytest.mark.parametrize(
    "translated",
    [
        f"/home/user/repo/.scratch/release/{VERSION}",
        f"mnt/z/repo/.scratch/release/{VERSION}",
        "/mnt/z/repo",
        f"/mnt/z/repo/../../home/me/.scratch/release/{VERSION}",
        f"{LINUX_SCRATCH}\n/mnt/z/other",
        "",
    ],
)
def test_a_wsl_path_outside_mnt_stops_the_cut_before_anything_runs_in_it(
    tmp_path: Path, translated: str
) -> None:
    root = _repo(tmp_path)
    # The preflight accepted the first translation; wsl_tests translates again once the
    # release commit exists, and its own check refuses that second answer.
    runner = FakeRunner(root, {"wsl wslpath": _on_call(2, Completed(0, f"{translated}\n"))})

    code, summary, _, _ = _cut(root, runner=runner)

    assert code == 1 and summary["failed_step"] == "wsl_tests"
    assert "not a path under /mnt/" in summary["reason"]
    assert runner.labels[-1] == "wsl wslpath"


@pytest.mark.parametrize("flags", [("--dry-run",), ()])
def test_a_wsl_path_outside_mnt_fails_the_read_only_wsl_preflight_before_any_bump_or_commit(
    tmp_path: Path, flags: tuple[str, ...]
) -> None:
    root = _repo(tmp_path)
    outside = f"/home/user/repo/.scratch/release/{VERSION}"
    runner = FakeRunner(root, {"wsl wslpath": Completed(0, f"{outside}\n")})

    code, summary, _, _ = _cut(root, *flags, runner=runner)

    # --dry-run runs this step, so it reports what the cut used to find only after committing.
    assert code == 1 and summary["failed_step"] == "wsl"
    assert "not a path under /mnt/" in summary["reason"] and outside in summary["reason"]
    statuses = _statuses(summary)
    # wsl is no longer the last preflight step: store_snapshot follows it and so is not run.
    before_wsl = PREFLIGHT[: PREFLIGHT.index("wsl")]
    assert {name: statuses[name] for name in before_wsl} == _passed(before_wsl, push=False)
    after_wsl = PREFLIGHT[PREFLIGHT.index("wsl") + 1 :]
    assert {statuses[name] for name in after_wsl + CUT} == {"not_run"}
    assert summary["recovery"] is None
    # Nothing past the read-only checks ran: no bump, no commit, no scratch directory.
    assert runner.labels == READ_ONLY_BEFORE_PRIVATE_NAMES
    assert release_metadata.canonical_version(root) == CURRENT
    assert not (root / ".scratch").exists()


@pytest.mark.parametrize(
    ("args", "python"),
    [
        ([], "python3"),
        (["--wsl-python", "python3"], "python3"),
        (["--wsl-python", WSL_VENV_PYTHON], WSL_VENV_PYTHON),
    ],
)
def test_wsl_python_names_the_interpreter_of_the_preflight_the_wsl_suite_and_the_plan(
    tmp_path: Path, args: list[str], python: str
) -> None:
    code, summary, lines, _ = _cut(_repo(tmp_path / "dry"), "--dry-run", *args)
    assert code == 0, summary["reason"]
    plan = {line.split()[1].rstrip(":"): line for line in lines if line.startswith("plan ")}
    assert f"wsl -e {python} -c '{WSL_IMPORT_PROBE}'" in plan["wsl"]
    assert f"PYTHONPATH=src {python} -m pytest" in plan["wsl_tests"]

    root = _repo(tmp_path / "cut")
    code, summary, _, runner = _cut(root, *args)
    assert code == 0, summary["reason"]
    # The read-only preflight and the suite in the archived tree run the same interpreter.
    (preflight,) = [call.argv for call in runner.calls if call.argv[:2] == ("wsl", "--cd")]
    assert preflight[2:] == (str(root), "-e", python, "-c", WSL_IMPORT_PROBE)
    (suite,) = runner.argv_of("wsl pytest")
    run = _guarded(suite)[1]
    assert run[: len(WSL_SHIMS)] == WSL_SHIMS
    assert run[len(WSL_SHIMS) :][:5] == ["env", "PYTHONPATH=src", python, "-m", "pytest"]


@pytest.mark.parametrize(
    "value",
    [
        "venv/bin/python",
        "./python3",
        "python",
        "C:\\Python312\\python.exe",
        "C:/Python312/python.exe",
        "\\\\wsl.localhost\\Ubuntu\\usr\\bin\\python3",
        "/root/my venv/bin/python",
        "/root/venv\\bin\\python",
        "/opt/a=b/python",
        "",
    ],
)
def test_wsl_python_refuses_anything_but_python3_or_an_absolute_posix_path(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], value: str
) -> None:
    runner = FakeRunner(_repo(tmp_path))

    with pytest.raises(SystemExit) as refused:
        _cut(tmp_path, "--wsl-python", value, runner=runner)

    assert refused.value.code == 2
    error = capsys.readouterr().err
    assert "argument --wsl-python: " in error
    assert "is not python3 or an absolute POSIX path" in error
    assert runner.calls == []


@pytest.mark.parametrize("response", [None, WSL_FAILURE])
def test_the_wsl_basetemp_is_under_wsl_tmp_and_removed_after_the_run_pass_or_fail(
    tmp_path: Path, response: Any
) -> None:
    root = _repo(tmp_path)
    runner = FakeRunner(root, {} if response is None else {"wsl pytest": response})

    code, summary, _, _ = _cut(root, runner=runner)

    assert code == (0 if response is None else 1), summary["reason"]
    # A failed node outside the baseline is rerun alone in that basetemp, before the removal.
    suites = runner.argv_of("wsl pytest")
    assert len(suites) == (1 if response is None else 2)
    assert all(f"--basetemp={WSL_BASETEMP}" in _guarded(suite)[1] for suite in suites)
    assert runner.labels[runner.labels.index("wsl pytest") + len(suites)] == "wsl rm"
    # The tree, the archive and the basetemp go before the run and after it, pass or fail.
    before, after = runner.argv_of("wsl rm")
    assert before == after
    assert _guarded(after) == (
        LINUX_SCRATCH,
        [
            "rm",
            "-rf",
            "--",
            WSL_TREE,
            f"{LINUX_SCRATCH}/head.tar",
            WSL_BASETEMP,
            f"{WSL_BASETEMP}-shims",
        ],
    )


def test_the_wsl_suite_needs_a_windows_host_unless_skipped(tmp_path: Path) -> None:
    code, summary, _, runner = _cut(_repo(tmp_path / "linux"), windows=False)
    assert code == 1 and summary["failed_step"] == "wsl"
    assert "--skip-wsl" in summary["reason"]
    assert "wsl python3" not in runner.labels

    code, summary, _, runner = _cut(_repo(tmp_path / "skipped"), "--skip-wsl", windows=False)
    assert code == 0, summary["reason"]
    assert _statuses(summary)["wsl"] == "skipped" and _statuses(summary)["wsl_tests"] == "skipped"
    assert not any(call.argv[0] == "wsl" for call in runner.calls)
    assert "git archive" not in runner.labels


def test_an_unreadable_wsl_baseline_stops_the_cut_before_anything_runs_in_wsl(
    tmp_path: Path,
) -> None:
    root = _repo(tmp_path)
    code, summary, _, runner = _cut(root, "--wsl-baseline", str(tmp_path / "missing.txt"))

    assert code == 1 and summary["failed_step"] == "wsl"
    assert "missing.txt" in summary["reason"] and "unreadable" in summary["reason"]
    assert "wsl python3" not in runner.labels


def test_failing_node_ids_come_only_from_the_short_summary_and_are_uncapped() -> None:
    nodes = [f"tests/test_many.py::test_{index}[{'x' * 400}]" for index in range(60)]
    output = (
        "F.E\nERROR captured output before the summary\n"
        f"{SUMMARY_HEADER}\n"
        "FAILED tests/test_a.py::test_x[a - b] - assert 0\n"
        "ERROR tests/test_b.py::test_y - fixture 'db' not found\n"
        "FAILED tests/test_a.py::test_x[a - b] - assert 0\n"
        "ERROR tests/test_c.py\n"
        + "".join(f"FAILED {node} - boom\n" for node in nodes)
        + "61 failed, 1 passed, 2 errors in 0.10s\n"
    )

    found = release_cut.failing_node_ids(output)

    assert found[:3] == ["tests/test_a.py::test_x[a - b]", "tests/test_b.py::test_y", "tests/test_c.py"]
    assert found[3:] == nodes
    assert release_cut.failing_node_ids("FAILED tests/x.py::test - no summary header\n") == []


# -- one serial rerun of the failed nodes ---------------------------------------------

HOST_NODE = "tests/test_a.py::test_x"
HOST_FAILURE = Completed(
    1,
    f"..F.\n{SUMMARY_HEADER}\nFAILED {HOST_NODE} - assert 0\n1 failed, 11 passed in 1.00s\n",
)
PASSED_ALONE = Completed(0, ".\n1 passed in 0.10s\n")
OVER_THE_CAP = release_cut.LOAD_RERUN_MAX_NODES + 1
HOST_LOG = f".scratch/release/{VERSION}/host_tests.log"
HOST_RERUN_LOG = f".scratch/release/{VERSION}/host_tests_rerun.log"
WSL_LOG = f".scratch/release/{VERSION}/wsl_tests.log"
WSL_RERUN_LOG = f".scratch/release/{VERSION}/wsl_tests_rerun.log"


def _full_then_alone(full: Any, alone: Any) -> Any:
    """A suite response: ``full`` for the xdist run, ``alone`` for the serial rerun of nodes."""

    def respond(call: Call) -> Any:
        command = _guarded(call.argv)[1] if call.argv[0] == "wsl" else list(call.argv)
        return alone if command[command.index("-n") + 1] == "0" else full

    return respond


def _many_nodes(count: int) -> list[str]:
    return [f"tests/test_many.py::test_{index}" for index in range(count)]


def _many_failures(count: int) -> Completed:
    lines = "".join(f"FAILED {node} - boom\n" for node in _many_nodes(count))
    return Completed(1, f"{SUMMARY_HEADER}\n{lines}{count} failed in 1.00s\n")


def _detail(summary: dict[str, Any], name: str) -> str:
    return next(step["detail"] for step in summary["steps"] if step["name"] == name)


def _plugins(argv: Sequence[str]) -> list[str]:
    """The plugins one suite run loads with -p, in the order it names them."""

    return [argv[index + 1] for index, token in enumerate(argv[:-1]) if token == "-p"]


def test_a_green_first_run_makes_no_rerun_and_both_suite_commands_stay_byte_identical(
    tmp_path: Path,
) -> None:
    root = _repo(tmp_path)

    code, summary, _, runner = _cut(root, "--push")

    assert code == 0, summary["reason"]
    assert runner.labels == FULL_CUT
    scratch = root / ".scratch" / "release" / VERSION
    # NF-2026-01131: both whole-suite runs stream each node to their progress record, named
    # after -n: the host's by its path here, the WSL one's by the path WSL names it by.
    assert runner.argv_of("pytest") == [
        (
            "python",
            "-m",
            "pytest",
            "-q",
            "-rfE",
            PYTEST_TIMEOUT,
            *HANG_OPTIONS,
            "-p",
            RECORDER_PLUGIN,
            "-n",
            "12",
            NO_RESTART,
            "-p",
            PROGRESS_PLUGIN,
            f"{PROGRESS_OPTION}={scratch / 'host_tests_progress.jsonl'}",
            f"--basetemp={scratch / 'b'}",
            "tests",
        )
    ]
    assert runner.argv_of("wsl pytest") == [
        (
            "wsl",
            "-e",
            "sh",
            "-c",
            f"cd -- {WSL_TREE} || exit 97; exec {shlex.join(WSL_SHIMS)} "
            "env PYTHONPATH=src python3 -m pytest "
            f"-q -rfE {PYTEST_TIMEOUT} {HANG} -p no:cacheprovider -o pythonpath= -n 12 "
            f"{NO_RESTART} "
            f"-p {PROGRESS_PLUGIN} {PROGRESS_OPTION}={LINUX_SCRATCH}/wsl_tests_progress.jsonl "
            f"--basetemp={WSL_BASETEMP} tests",
        )
    ]
    assert _detail(summary, "host_tests") == "12 passed in 1.00s with 12 worker(s) on 16 core(s)"
    assert _detail(summary, "wsl_tests") == "WSL suite passed: 12 passed in 1.00s"
    assert not (root / HOST_RERUN_LOG).exists() and not (root / WSL_RERUN_LOG).exists()


def test_a_host_node_that_passes_alone_continues_the_cut_and_the_report_names_it(
    tmp_path: Path,
) -> None:
    root = _repo(tmp_path)
    runner = FakeRunner(root, {"pytest": _full_then_alone(HOST_FAILURE, PASSED_ALONE)})

    code, summary, _, _ = _cut(root, "--push", runner=runner)

    assert code == 0, summary["reason"]
    assert _statuses(summary)["host_tests"] == "ok"
    assert _detail(summary, "host_tests") == (
        "1 failed, 11 passed in 1.00s with 12 worker(s) on 16 core(s); "
        f"1 failed node(s) passed alone: {HOST_NODE}"
    )
    assert (root / HOST_LOG).is_file() and (root / HOST_RERUN_LOG).is_file()
    after = FULL_CUT.index("pytest") + 1
    assert runner.labels == [*FULL_CUT[:after], "pytest", *FULL_CUT[after:]]
    full, rerun = runner.argv_of("pytest")
    assert full[full.index("-n") + 1] == "12" and full[-1] == "tests"
    scratch = root / ".scratch" / "release" / VERSION
    assert rerun == (
        "python",
        "-m",
        "pytest",
        "-q",
        "-rfE",
        PYTEST_TIMEOUT,
        *HANG_OPTIONS,
        "-n",
        "0",
        NO_RESTART,
        # NF-2026-01131: a record of its own, so a stall names its node while the whole
        # run's progress record stays as that run left it.
        "-p",
        PROGRESS_PLUGIN,
        f"{PROGRESS_OPTION}={scratch / 'host_tests_rerun_inflight.jsonl'}",
        f"--basetemp={scratch / 'br'}",
        HOST_NODE,
    )


@pytest.mark.parametrize("exit_code", [1, 2, 4, 5])
def test_a_host_node_that_does_not_pass_alone_stops_the_cut_and_names_it_and_both_logs(
    tmp_path: Path, exit_code: int
) -> None:
    root = _repo(tmp_path)
    alone = Completed(exit_code, f"{SUMMARY_HEADER}\nFAILED {HOST_NODE} - assert 0\n1 failed\n")
    runner = FakeRunner(root, {"pytest": _full_then_alone(HOST_FAILURE, alone)})

    code, summary, _, _ = _cut(root, "--push", runner=runner)

    assert code == 1 and summary["failed_step"] == "host_tests"
    assert HOST_NODE in summary["reason"]
    assert HOST_LOG in summary["reason"] and HOST_RERUN_LOG in summary["reason"]
    # Exactly one rerun, and nothing of the cut ran after it.
    assert runner.labels == [*FULL_CUT[: FULL_CUT.index("pytest") + 1], "pytest"]


@pytest.mark.parametrize(
    ("response", "last_line"),
    [
        (
            Completed(
                2,
                f"{SUMMARY_HEADER}\nERROR {HOST_NODE}\n"
                "!!! Interrupted: 1 error during collection !!!\n",
            ),
            "!!! Interrupted: 1 error during collection !!!",
        ),
        (Completed(1, "", "Fatal Python error: boom\n"), "Fatal Python error: boom"),
        (_many_failures(OVER_THE_CAP), f"{OVER_THE_CAP} failed in 1.00s"),
    ],
    ids=["exit_2", "exit_1_without_a_node_id", "over_the_cap"],
)
def test_a_host_failure_load_cannot_explain_makes_one_pytest_call_and_fails_as_before(
    tmp_path: Path, response: Any, last_line: str
) -> None:
    root = _repo(tmp_path)
    runner = FakeRunner(root, {"pytest": response})

    code, summary, _, _ = _cut(root, "--push", runner=runner)

    assert code == 1 and summary["failed_step"] == "host_tests"
    assert summary["reason"] == f"pytest exited {response.returncode}: {last_line} (log {HOST_LOG})"
    assert runner.labels == FULL_CUT[: FULL_CUT.index("pytest") + 1]
    assert not (root / HOST_RERUN_LOG).exists()


def test_a_wsl_node_that_passes_alone_continues_the_cut_and_the_report_names_it(
    tmp_path: Path,
) -> None:
    root = _repo(tmp_path)
    runner = FakeRunner(root, {"wsl pytest": _full_then_alone(WSL_FAILURE, PASSED_ALONE)})

    code, summary, _, _ = _cut(root, "--push", runner=runner)

    assert code == 0, summary["reason"]
    assert _statuses(summary)["wsl_tests"] == "ok"
    assert _detail(summary, "wsl_tests") == (
        f"1 WSL failure(s) passed alone: {WSL_NODE}; "
        "0 failure(s) in the baseline: 1 failed, 4 passed in 1.00s"
    )
    assert (root / WSL_LOG).is_file() and (root / WSL_RERUN_LOG).is_file()
    # The rerun needs the tree, so it runs after the full run and before the final rm.
    after = FULL_CUT.index("wsl pytest") + 1
    assert runner.labels == [*FULL_CUT[:after], "wsl pytest", *FULL_CUT[after:]]
    full, rerun = runner.argv_of("wsl pytest")
    assert _guarded(full)[1][-1] == "tests"
    assert _guarded(rerun) == (
        WSL_TREE,
        [
            *WSL_SHIMS,
            "env",
            "PYTHONPATH=src",
            "python3",
            "-m",
            "pytest",
            "-q",
            "-rfE",
            PYTEST_TIMEOUT,
            *HANG_OPTIONS,
            "-p",
            "no:cacheprovider",
            "-o",
            "pythonpath=",
            "-n",
            "0",
            NO_RESTART,
            # NF-2026-01131: a record of its own, named by the path WSL gives the scratch.
            "-p",
            PROGRESS_PLUGIN,
            f"{PROGRESS_OPTION}={LINUX_SCRATCH}/wsl_tests_rerun_inflight.jsonl",
            f"--basetemp={WSL_BASETEMP}",
            WSL_NODE,
        ],
    )


@pytest.mark.parametrize("exit_code", [1, 4, 5, 97])
def test_a_wsl_node_that_does_not_pass_alone_stops_the_cut_with_todays_text_and_both_logs(
    tmp_path: Path, exit_code: int
) -> None:
    root = _repo(tmp_path)
    runner = FakeRunner(root, {"wsl pytest": _full_then_alone(WSL_FAILURE, Completed(exit_code))})

    code, summary, _, _ = _cut(root, "--push", runner=runner)

    assert code == 1 and summary["failed_step"] == "wsl_tests"
    assert summary["reason"] == (
        f"1 WSL failure(s) not in the baseline: {WSL_NODE} (logs {WSL_LOG}, {WSL_RERUN_LOG})"
    )
    after = FULL_CUT.index("wsl pytest") + 1
    assert runner.labels == [*FULL_CUT[:after], "wsl pytest", "wsl rm"]


def test_only_the_wsl_nodes_outside_the_baseline_are_rerun(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    baseline = tmp_path / "wsl-baseline.txt"
    _write(baseline, f"{WSL_NODE}\n")
    new_node = "tests/test_new.py::test_new[a b]"
    full = Completed(
        1,
        f"{SUMMARY_HEADER}\n"
        f"FAILED {WSL_NODE} - AssertionError: 0o644\n"
        f"FAILED {new_node} - assert 0\n"
        "2 failed in 1.00s\n",
    )
    runner = FakeRunner(root, {"wsl pytest": _full_then_alone(full, PASSED_ALONE)})

    code, summary, _, _ = _cut(root, "--wsl-baseline", str(baseline), runner=runner)

    assert code == 0, summary["reason"]
    _, rerun = runner.argv_of("wsl pytest")
    command = _guarded(rerun)[1]
    assert command[-1] == new_node and WSL_NODE not in command
    assert _detail(summary, "wsl_tests") == (
        f"1 WSL failure(s) passed alone: {new_node}; "
        "1 failure(s) in the baseline: 2 failed in 1.00s"
    )


def test_a_wsl_run_whose_failures_are_all_in_the_baseline_makes_one_wsl_pytest_call(
    tmp_path: Path,
) -> None:
    root = _repo(tmp_path)
    baseline = tmp_path / "wsl-baseline.txt"
    _write(baseline, f"{WSL_NODE}\n")
    runner = FakeRunner(root, {"wsl pytest": WSL_FAILURE})

    code, summary, _, _ = _cut(root, "--wsl-baseline", str(baseline), runner=runner)

    assert code == 0, summary["reason"]
    assert len(runner.argv_of("wsl pytest")) == 1
    assert not (root / WSL_RERUN_LOG).exists()


@pytest.mark.parametrize(
    ("response", "reason"),
    [
        (
            Completed(
                2,
                f"{SUMMARY_HEADER}\nERROR {WSL_NODE}\n"
                "!!! Interrupted: 1 error during collection !!!\n",
            ),
            "WSL pytest exited 2: !!! Interrupted: 1 error during collection !!!",
        ),
        (
            Completed(1, "", "/usr/bin/python3: No module named pytest\n"),
            "WSL pytest exited 1 without naming a failing node id",
        ),
        (
            _many_failures(OVER_THE_CAP),
            f"{OVER_THE_CAP} WSL failure(s) not in the baseline: "
            f"{', '.join(_many_nodes(5))} (+{OVER_THE_CAP - 5} more)",
        ),
    ],
    ids=["exit_2", "exit_1_without_a_node_id", "over_the_cap"],
)
def test_a_wsl_failure_load_cannot_explain_makes_one_wsl_pytest_call_and_fails_as_before(
    tmp_path: Path, response: Any, reason: str
) -> None:
    root = _repo(tmp_path)
    runner = FakeRunner(root, {"wsl pytest": response})

    code, summary, _, _ = _cut(root, runner=runner)

    assert code == 1 and summary["failed_step"] == "wsl_tests"
    assert summary["reason"] == f"{reason} (log {WSL_LOG})"
    assert len(runner.argv_of("wsl pytest")) == 1
    assert runner.labels[-2:] == ["wsl pytest", "wsl rm"]
    assert not (root / WSL_RERUN_LOG).exists()


@pytest.mark.parametrize("suite", ["pytest", "wsl pytest"])
def test_exactly_the_cap_of_failed_nodes_is_still_rerun_serially(
    tmp_path: Path, suite: str
) -> None:
    root = _repo(tmp_path)
    cap = release_cut.LOAD_RERUN_MAX_NODES
    runner = FakeRunner(root, {suite: _full_then_alone(_many_failures(cap), PASSED_ALONE)})

    code, summary, _, _ = _cut(root, runner=runner)

    assert code == 0, summary["reason"]
    _, rerun = runner.argv_of(suite)
    command = _guarded(rerun)[1] if suite == "wsl pytest" else list(rerun)
    assert command[-cap:] == _many_nodes(cap)
    assert command[command.index("-n") + 1] == "0"
    detail = _detail(summary, "host_tests" if suite == "pytest" else "wsl_tests")
    assert ", ".join(_many_nodes(cap)) in detail


@pytest.mark.parametrize("suite", ["pytest", "wsl pytest"])
@pytest.mark.parametrize(
    "node",
    [
        "--collect-only",
        "../x.py::t",
        "/abs/x.py::t",
        "C:/x.py::t",
        "tests/../x.py::t",
        "tests/..\\x.py::t",
    ],
)
def test_a_node_id_outside_tests_is_never_handed_to_pytest(
    tmp_path: Path, suite: str, node: str
) -> None:
    root = _repo(tmp_path)
    failure = Completed(1, f"{SUMMARY_HEADER}\nFAILED {node} - assert 0\n1 failed in 1.00s\n")
    runner = FakeRunner(root, {suite: failure})

    code, summary, _, _ = _cut(root, runner=runner)

    assert code == 1, summary["reason"]
    assert len(runner.argv_of(suite)) == 1


def test_a_parametrized_id_may_hold_dots_and_spaces_and_is_still_rerun(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    node = "tests/test_x.py::test_x[../a b]"
    failure = Completed(1, f"{SUMMARY_HEADER}\nFAILED {node} - assert 0\n1 failed in 1.00s\n")
    runner = FakeRunner(root, {"pytest": _full_then_alone(failure, PASSED_ALONE)})

    code, summary, _, _ = _cut(root, runner=runner)

    assert code == 0, summary["reason"]
    assert runner.argv_of("pytest")[1][-1] == node


# -- push, force, dry run ---------------------------------------------------------


def test_git_push_runs_only_with_push_and_never_forces(tmp_path: Path) -> None:
    code, summary, _, runner = _cut(_repo(tmp_path / "local"))
    assert code == 0, summary["reason"]
    assert "git push" not in runner.labels
    push = next(step for step in summary["steps"] if step["name"] == "push")
    assert push["status"] == "skipped" and "--push not given" in push["detail"]

    code, summary, _, runner = _cut(_repo(tmp_path / "pushed"), "--push")
    assert code == 0, summary["reason"]
    # NF-2026-03197: main alone, then the tag alone once the CI of the release commit is green.
    assert runner.argv_of("git push") == [
        ("git", "push", "origin", "refs/heads/main"),
        ("git", "push", "origin", f"refs/tags/{TAG}"),
    ]
    for call in runner.calls:
        assert not {"--force", "-f", "--force-with-lease", "--mirror", "--delete"} & set(call.argv)
        assert not any(token.startswith(("+", "--force")) for token in call.argv[1:])


def test_dry_run_prints_the_plan_and_runs_no_mutating_step(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    before = {path: path.read_bytes() for path in root.rglob("*") if path.is_file()}

    code, summary, lines, runner = _cut(root, "--dry-run", "--push")

    assert code == 0, summary["reason"]
    assert summary["dry_run"] is True
    assert runner.labels == _with_gh(READ_ONLY)
    assert {path: path.read_bytes() for path in root.rglob("*") if path.is_file()} == before
    assert not (root / ".scratch").exists()
    statuses = _statuses(summary)
    assert {name: statuses[name] for name in PREFLIGHT} == _passed(PREFLIGHT)
    assert statuses[NO_LIST_STEP] == "skipped"
    assert [statuses[name] for name in CUT] == ["planned"] * len(CUT)
    plan = [line for line in lines if line.startswith("plan ")]
    assert [line.split()[1].rstrip(":") for line in plan] == STEP_ORDER
    assert any("git push origin refs/heads/main" in line for line in plan)
    assert any(f"git push origin refs/tags/{TAG}" in line for line in plan)


def test_dry_run_still_stops_at_the_first_failing_check(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    runner = FakeRunner(root, {"git symbolic-ref": Completed(0, "topic\n")})

    code, summary, _, _ = _cut(root, "--dry-run", runner=runner)

    assert code == 1 and summary["failed_step"] == "branch"
    assert runner.labels == ["git status", "git symbolic-ref"]
    assert {_statuses(summary)[name] for name in CUT} == {"not_run"}


@pytest.mark.parametrize("version", ["/0.13.0", "C:/0.13.0"])
def test_a_rooted_or_drive_qualified_version_fails_the_version_step_under_dry_run(
    tmp_path: Path, version: str
) -> None:
    root = _repo(tmp_path)

    code, summary, lines, runner = _cut(root, "--dry-run", version=version)

    assert code == 1 and summary["failed_step"] == "version"
    assert "MAJOR.MINOR.PATCH" in summary["reason"]
    assert {_statuses(summary)[name] for name in STEP_ORDER[1:]} == {"not_run"}
    # No plan line, so no scratch path, is built from a VERSION the version step refused.
    assert not any(line.startswith("plan ") for line in lines)
    assert lines[-1] == json.dumps(summary, sort_keys=True)
    assert runner.calls == [] and not (root / ".scratch").exists()


# -- host suite --------------------------------------------------------------------


@pytest.mark.parametrize(
    ("cores", "workers"), [(32, 24), (16, 12), (8, 6), (4, 3), (2, 1), (1, 1), (None, 1)]
)
def test_host_workers_derive_from_cpu_count_with_a_quarter_headroom(
    cores: int | None, workers: int
) -> None:
    assert release_cut.host_test_workers(cores) == workers


@pytest.mark.parametrize(("cores", "flag"), [(16, "12"), (6, "4"), (2, "0")])
def test_the_host_suite_carries_the_derived_worker_count_and_an_in_repo_basetemp(
    tmp_path: Path, cores: int, flag: str
) -> None:
    root = _repo(tmp_path)
    code, summary, _, runner = _cut(root, cpu_count=cores)
    assert code == 0, summary["reason"]

    (argv,) = runner.argv_of("pytest")
    assert argv[:3] == ("python", "-m", "pytest") and argv[-1] == "tests"
    assert argv[argv.index("-n") + 1] == flag
    (basetemp,) = [token for token in argv if token.startswith("--basetemp=")]
    assert Path(basetemp.split("=", 1)[1]).is_relative_to(root / ".scratch" / "release")
    assert (root / ".scratch" / "release" / VERSION / "host_tests.log").is_file()


# -- earlier versions' basetemps (NF-2026-02429) ----------------------------------------


def _earlier_cut_scratch(root: Path) -> Path:
    """What the cut of CURRENT left in its scratch directory: both basetemps and a log."""

    earlier = root / ".scratch" / "release" / CURRENT
    _write(earlier / "b" / "popen-gw0" / "test_x0" / "out.txt", "earlier run")
    _write(earlier / "br" / "test_x0" / "out.txt", "earlier rerun")
    _write(earlier / "host_tests.log", "earlier log")
    return earlier


def test_a_cut_prunes_earlier_versions_basetemps_while_its_host_suite_runs(
    tmp_path: Path,
) -> None:
    root = _repo(tmp_path)
    earlier = _earlier_cut_scratch(root)
    scratch = root / ".scratch" / "release" / VERSION
    # An earlier attempt of this very cut left its basetemps (NF-2026-03135).
    _write(scratch / "b" / "kept.txt", "an earlier attempt's basetemp")
    _write(scratch / "br" / "kept.txt", "an earlier attempt's rerun basetemp")
    pruning, suite_ran = threading.Event(), threading.Event()
    seen: list[bool] = []

    def host_suite(_call: Call) -> None:
        # The prune started with the cut, so it is under way before this suite ends ...
        assert pruning.wait(30), "no prune ran beside the host suite"
        # ... and pytest finds neither basetemp of the earlier attempt to delete serially.
        seen.append((scratch / "b").exists() or (scratch / "br").exists())
        suite_ran.set()
        return None  # the passing default

    def rmtree(path: str, *, onexc: Any) -> None:
        # ... and it removes only once the suite runs, so the cut never waits for it first.
        pruning.set()
        if not suite_ran.wait(30):
            raise TimeoutError("the host suite never ran beside the prune")
        shutil.rmtree(path, onexc=onexc)

    runner = FakeRunner(root, {"pytest": host_suite})
    code, summary, lines, _ = _cut(root, "--push", runner=runner, rmtree=rmtree)

    assert code == 0, summary["reason"]
    assert seen == [False]
    removed = [
        f".scratch/release/{CURRENT}/b",
        f".scratch/release/{CURRENT}/br",
        f".scratch/release/{VERSION}/bx-1",
        f".scratch/release/{VERSION}/bx-2",
    ]
    assert summary["pruned_basetemps"] == {
        "state": "done",
        "removed": removed,
        "count": 4,
        "errors": [],
    }
    assert not (earlier / "b").exists() and not (earlier / "br").exists()
    assert (earlier / "host_tests.log").read_text(encoding="utf-8") == "earlier log"
    assert not (scratch / "bx-1").exists() and not (scratch / "bx-2").exists()
    # One line names them, just above the summary, as nothing failed.
    assert lines[-2] == f"pruned  basetemps: 4 earlier basetemp(s) removed: {', '.join(removed)}"


def test_a_failing_prune_is_reported_and_never_changes_the_cuts_result(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    earlier = _earlier_cut_scratch(root)

    def refusing(path: str, *, onexc: Any) -> None:
        raise PermissionError(13, "Access is denied", path)  # EACCES

    code, summary, lines, runner = _cut(root, "--push", rmtree=refusing)

    assert code == 0, summary["reason"]
    assert summary["ok"] is True and summary["failed_step"] is None
    assert _statuses(summary) == _passed(STEP_ORDER) and runner.labels == FULL_CUT
    assert summary["pruned_basetemps"] == {
        "state": "done",
        "removed": [],
        "count": 0,
        "errors": [
            f".scratch/release/{CURRENT}/b: PermissionError: Access is denied",
            f".scratch/release/{CURRENT}/br: PermissionError: Access is denied",
        ],
    }
    assert (earlier / "b").is_dir() and (earlier / "br").is_dir()
    assert lines[-2].startswith(
        "pruned  basetemps: 0 earlier basetemp(s) removed; 2 not removed: "
    )


@pytest.mark.parametrize(
    ("args", "responses"),
    [(("--dry-run",), {}), ((), {"git symbolic-ref": Completed(0, "topic\n")})],
    ids=["dry_run", "failed_preflight"],
)
def test_no_prune_runs_unless_the_cut_starts(
    tmp_path: Path, args: tuple[str, ...], responses: dict[str, Any]
) -> None:
    root = _repo(tmp_path)
    earlier = _earlier_cut_scratch(root)

    _, summary, lines, _ = _cut(root, *args, runner=FakeRunner(root, responses))

    assert summary["pruned_basetemps"] == {
        "state": "not_run",
        "removed": [],
        "count": 0,
        "errors": [],
    }
    assert (earlier / "b").is_dir() and (earlier / "br").is_dir()
    assert not any(line.startswith("pruned ") for line in lines)


# -- worktree and release commit ------------------------------------------------------


def test_a_dirty_path_outside_the_release_documents_stops_the_cut(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    runner = FakeRunner(root, {"git status": _status(" M CHANGELOG.md", "?? docs/notes.md")})

    code, summary, _, _ = _cut(root, runner=runner)

    assert code == 1 and summary["failed_step"] == "worktree"
    assert "docs/notes.md" in summary["reason"] and "CHANGELOG.md" not in summary["reason"]
    assert runner.labels == ["git status"]


def test_release_documents_and_allow_dirty_paths_may_be_dirty_but_only_the_former_commit(
    tmp_path: Path,
) -> None:
    root = _repo(tmp_path)
    status = _status(
        " M CHANGELOG.md",
        " M README.md",
        " M vscode-extension/README.md",
        " M .aiworkhub/releases.jsonl",
        "?? docs/notes.md",
        "R  docs/new.md",
        "docs/old.md",
    )
    runner = FakeRunner(root, {"git status": status})

    code, summary, _, _ = _cut(root, "--allow-dirty", "docs/", runner=runner)

    assert code == 0, summary["reason"]
    (commit,) = runner.argv_of("git commit")
    assert commit[:5] == ("git", "commit", "-m", f"release: {VERSION}", "--")
    assert set(commit[5:]) == {
        release_metadata.CANONICAL_VERSION_FILE,
        *release_metadata.PROJECTION_FILES,
        *release_metadata.RELEASE_DOCUMENTS,
    }
    assert not {"-a", "--all", "docs/notes.md", "docs/"} & set(commit)
    assert release_cut.RELEASE_LEDGER not in commit  # host-local, never committed


def test_a_head_that_already_carries_the_version_is_the_release_commit_of_the_cut(
    tmp_path: Path,
) -> None:
    # NF-2026-02888 refused this state (no release commit to make) in the version step.
    # NF-2026-03197: it is what a cut whose CI was red leaves, with or without a fix commit on
    # top, so the cut releases HEAD as VERSION and makes no empty release commit.
    root = _repo(tmp_path, current=VERSION)

    code, summary, _, runner = _cut(root)

    assert code == 0, summary["reason"]
    assert "git commit" not in runner.labels and "git log" not in runner.labels
    details = {step["name"]: step["detail"] for step in summary["steps"]}
    assert f"HEAD already carries {VERSION} in every release file" in details["bump"]
    assert f"HEAD {RELEASE_SHA} already carries {VERSION}" in details["commit"]
    assert runner.argv_of("git tag") == [("git", "tag", TAG)]


def test_a_committed_local_build_with_a_dirty_release_document_still_commits_it(
    tmp_path: Path,
) -> None:
    root = _repo(tmp_path, current=VERSION)
    runner = FakeRunner(root, {"git status": _status(" M CHANGELOG.md")})

    code, summary, _, _ = _cut(root, runner=runner)

    assert code == 0, summary["reason"]
    assert "local build" in summary["steps"][0]["detail"]
    (commit,) = runner.argv_of("git commit")
    assert commit[:5] == ("git", "commit", "-m", f"release: {VERSION}", "--")
    assert "git log" not in runner.labels


def test_a_local_build_with_uncommitted_projections_is_still_refused_by_the_worktree_step(
    tmp_path: Path,
) -> None:
    root = _repo(tmp_path, current=VERSION)
    runner = FakeRunner(root, {"git status": _status(" M src/aiworkhub/_version.py")})

    code, summary, _, _ = _cut(root, runner=runner)

    assert code == 1 and summary["failed_step"] == "worktree"
    assert "src/aiworkhub/_version.py" in summary["reason"]
    assert not {"pytest", "git commit", "git log"} & set(runner.labels)


def test_a_generated_file_must_be_clean_even_under_allow_dirty(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    runner = FakeRunner(root, {"git status": _status(" M server.json")})

    code, summary, _, _ = _cut(root, "--allow-dirty", "server.json", runner=runner)

    assert code == 1 and summary["failed_step"] == "worktree"
    assert "generated by the bump" in summary["reason"]


@pytest.mark.parametrize("raw", ["../outside.txt", "/etc/hosts", "C:/Windows", "docs/../..", "."])
def test_allow_dirty_must_name_a_path_inside_the_repository(tmp_path: Path, raw: str) -> None:
    code, summary, _, runner = _cut(_repo(tmp_path), "--allow-dirty", raw)

    assert code == 1 and summary["failed_step"] == "worktree"
    assert "not a path inside the repository" in summary["reason"]
    assert runner.calls == []


@pytest.mark.parametrize(
    "raw",
    [
        "vscode-extension",
        "vscode-extension/media/",
        "VSCode-Extension",
        "src",
        "src/aiworkhub/recipes",
    ],
)
def test_allow_dirty_may_not_cover_what_the_package_step_builds_the_vsix_from(
    tmp_path: Path, raw: str
) -> None:
    root = _repo(tmp_path)

    code, summary, lines, runner = _cut(root, "--allow-dirty", "docs", raw)

    assert code == 1 and summary["failed_step"] == "worktree"
    assert repr(raw) in summary["reason"] and "VSIX" in summary["reason"]
    # Refused before any step ran: not even the read-only checks.
    statuses = _statuses(summary)
    assert statuses.pop("worktree") == "failed" and set(statuses.values()) == {"not_run"}
    assert runner.calls == [] and lines[-2] == f"FAILED  worktree: {summary['reason']}"


def test_dirty_paths_reads_porcelain_z_with_both_sides_of_a_rename() -> None:
    raw = " M CHANGELOG.md\0R  docs/new.md\0docs/old.md\0?? notes with space.md\0"
    assert release_cut.dirty_paths(raw) == [
        "CHANGELOG.md",
        "docs/new.md",
        "docs/old.md",
        "notes with space.md",
    ]
    with pytest.raises(ValueError, match="unparseable"):
        release_cut.dirty_paths("garbage\0")


# Real git, which cannot read its cwd in the AppContainer validation lane (NF-2026-01044).
@pytest.mark.usefixtures("native_git_cwd_or_skip")
def test_the_real_runner_keeps_the_nul_separators_of_git_status_z(tmp_path: Path) -> None:
    if shutil.which("git") is None:
        pytest.skip("git is not on PATH")
    # Only this repository's git: an inherited GIT_DIR must not redirect these commands.
    env = {key: value for key, value in os.environ.items() if not key.upper().startswith("GIT_")}
    repo = tmp_path / "repo"
    _write(repo / "docs" / "first.txt", "first\n")
    _write(repo / "notes" / "second.txt", "second\n")
    init = release_cut.run_subprocess(["git", "init", "--quiet"], cwd=repo, env=env, timeout=120)
    assert init.returncode == 0, init.output

    status = release_cut.run_subprocess(
        ["git", "status", "--porcelain=v1", "-z", "--untracked-files=all"],
        cwd=repo,
        env=env,
        timeout=120,
    )

    assert status.returncode == 0, status.output
    assert status.stdout.split("\0") == ["?? docs/first.txt", "?? notes/second.txt", ""]
    # --allow-dirty docs covers the first path only, so the second still refuses the cut.
    host = release_cut.Host(
        root=repo,
        runner=release_cut.run_subprocess,
        python=sys.executable,
        cpu_count=1,
        env=env,
        is_windows=False,
        out=lambda line: None,
    )
    cut = release_cut.ReleaseCut(release_cut.Options(VERSION, allow_dirty=("docs",)), host)
    with pytest.raises(release_cut.StepFailed) as refused:
        cut._step_worktree()
    assert str(refused.value) == (
        "dirty outside the release documents and --allow-dirty: notes/second.txt"
    )


def test_only_wsl_output_drops_its_nuls() -> None:
    assert release_cut._decode(b"?? a\0?? b\0", wsl=False) == "?? a\0?? b\0"
    assert release_cut._decode("no distribution\n".encode("utf-16-le"), wsl=True) == (
        "no distribution\n"
    )
    for program in ("wsl", "wsl.exe", "WSL.EXE", "C:\\Windows\\System32\\wsl.exe"):
        assert release_cut._is_wsl(program), program
    for program in ("git", "npm", "C:\\Program Files\\Git\\cmd\\git.exe"):
        assert not release_cut._is_wsl(program), program


def test_the_receipt_is_release_receipt_record_of_the_packaged_vsix(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    code, summary, _, runner = _cut(root)
    assert code == 0, summary["reason"]
    assert runner.argv_of("receipt record") == [
        (
            "python",
            "scripts/release_receipt.py",
            "record",
            "--version",
            VERSION,
            "--vsix",
            VSIX,
            "--repo-root",
            str(root),
        )
    ]
    assert runner.labels.index("receipt record") > runner.labels.index("wsl pytest")


# -- single definitions ------------------------------------------------------------------


def test_projection_files_are_the_files_projected_versions_reads(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    read = {key.split("#", 1)[0] for key in release_metadata.projected_versions(root)}
    assert read == set(release_metadata.PROJECTION_FILES)
    assert release_metadata.check(root)["canonical_source"] == release_metadata.CANONICAL_VERSION_FILE


def test_the_release_ledger_is_the_one_release_receipt_appends_to() -> None:
    sdlc_deploy_proof = pytest.importorskip("aiworkhub.sdlc_deploy_proof")
    assert release_cut.RELEASE_LEDGER == "/".join(sdlc_deploy_proof.LEDGER_REL)


def test_the_packaged_roots_are_the_trees_package_vsix_copies_from() -> None:
    script = ROOT / "vscode-extension" / "test" / "package-vsix.js"
    if not script.is_file():
        pytest.skip("vscode-extension/test/package-vsix.js is not in this checkout")
    source = script.read_text(encoding="utf-8")
    # The extension's files are copied from vscode-extension, the runtime from src/aiworkhub.
    assert 'const PY_RUNTIME_SRC = path.join(root, "..", "src", "aiworkhub");' in source
    assert release_cut.PACKAGED_ROOTS == (release_cut.EXTENSION_DIR, "src/aiworkhub")


# -- the test-impact lane (NF-2026-02220 part C) ----------------------------------------

IMPACT_BASE = "v0.12.99"
IMPACT_MODULE = "src/aiworkhub/alpha.py"
IMPACT_TEST = "tests/test_alpha.py"
IMPACT_NODE = f"{IMPACT_TEST}::test_alpha"
RATCHET = "tests/test_module_size_ratchet.py"
# What _last_release_tag asks git: the nearest tag that is v and a release triple.
DESCRIBE = (
    "git",
    "describe",
    "--tags",
    "--abbrev=0",
    "--match",
    "v[0-9]*.[0-9]*.[0-9]*",
    "--exclude",
    "v*[!0-9.]*",
    "--exclude",
    "*.*.*.*",
    "--exclude",
    "v0[0-9]*",
    "--exclude",
    "*.0[0-9]*",
    "--first-parent",
    "HEAD",
)


class FakeSelector:
    """Stands in for test_impact_select.select_tests(root, base); records each call."""

    def __init__(self, result: Any = None, error: Exception | None = None) -> None:
        self.result, self.error = result, error
        self.calls: list[tuple[Path, str]] = []

    def __call__(self, root: Path, base: str) -> Any:
        self.calls.append((root, base))
        if self.error is not None:
            raise self.error
        return self.result


def _selection(
    *,
    full: tuple[str, ...] = (),
    selected: dict[str, tuple[str, ...]] | None = None,
    changed: tuple[str, ...] = (IMPACT_MODULE,),
) -> Any:
    _, impact = release_cut._impact_modules()
    chosen = {IMPACT_NODE: (f"executes:{IMPACT_MODULE}::alpha",)} if selected is None else selected
    return impact.Selection(bool(full), full, {} if full else chosen, changed)


def _impact_repo(root: Path) -> Path:
    """A cut repository with a map recorded for IMPACT_MODULE as it is on disk now."""

    _repo(root)
    neighbours, impact = release_cut._impact_modules()
    _write(root / IMPACT_MODULE, "def alpha():\n    return 1\n")
    for test in (*neighbours.INVARIANT_TESTS, IMPACT_TEST):
        _write(root / test, "def test_alpha():\n    pass\n")
    digests = {IMPACT_MODULE: impact.content_digest((root / IMPACT_MODULE).read_bytes())}
    payload = {"schema_id": impact.SCHEMA_ID, "digests": digests}
    _write(impact.map_directory(root) / impact.MAP_FILE_NAME, json.dumps(payload))
    return root


def _tagged(root: Path) -> FakeRunner:
    return FakeRunner(root, {"git describe": Completed(0, f"{IMPACT_BASE}\n")})


def _suite_targets(runner: FakeRunner) -> tuple[list[str], list[str]]:
    """What the host suite and the WSL suite ran: the tokens after their basetemp."""

    (host,) = runner.argv_of("pytest")
    (suite,) = runner.argv_of("wsl pytest")
    wsl = _guarded(suite)[1]

    def after_basetemp(argv: Sequence[str]) -> list[str]:
        argv = list(argv)
        index = next(i for i, token in enumerate(argv) if token.startswith("--basetemp="))
        return argv[index + 1 :]

    return after_basetemp(host), after_basetemp(wsl)


def test_the_invariant_tests_hold_the_module_size_ratchet() -> None:
    neighbours, _ = release_cut._impact_modules()
    assert RATCHET in neighbours.INVARIANT_TESTS


def test_a_fresh_map_runs_one_selection_on_host_and_wsl_with_the_ratchet(tmp_path: Path) -> None:
    root = _impact_repo(tmp_path)
    selector = FakeSelector(_selection())
    runner = _tagged(root)

    code, summary, _, _ = _cut(root, runner=runner, selector=selector)

    assert code == 0, summary["reason"]
    assert runner.labels == _with_key_scan(LOCAL_CUT)
    assert runner.argv_of("git describe") == [DESCRIBE, DESCRIBE]  # private_names, then host_tests
    assert selector.calls == [(root, IMPACT_BASE)]
    host, wsl = _suite_targets(runner)
    assert host == wsl
    neighbours, _ = release_cut._impact_modules()
    assert set(host) == {IMPACT_NODE, *neighbours.INVARIANT_TESTS}
    assert RATCHET in host and "tests" not in host
    # The multicore rule is unchanged: the xdist flag is still derived from the cores.
    (argv,) = runner.argv_of("pytest")
    assert argv[argv.index("-n") + 1] == "12"
    assert summary["test_selection"] == {
        "lane": "impact_map",
        "base_tag": IMPACT_BASE,
        "selected_count": len(host),
        "fallback_reason": None,
    }


def test_a_changed_test_file_is_selected_whole_in_the_impact_lane(tmp_path: Path) -> None:
    root = _impact_repo(tmp_path)
    changed_test = "tests/test_beta.py"
    _write(root / changed_test, "def test_beta():\n    pass\n")
    selector = FakeSelector(_selection(changed=(IMPACT_MODULE, changed_test)))

    code, summary, _, runner = _cut(root, runner=_tagged(root), selector=selector)

    assert code == 0, summary["reason"]
    host, wsl = _suite_targets(runner)
    assert host == wsl and changed_test in host and RATCHET in host
    assert summary["test_selection"]["lane"] == "impact_map"


def test_the_serial_rerun_in_the_impact_lane_still_names_only_the_failed_nodes(
    tmp_path: Path,
) -> None:
    root = _impact_repo(tmp_path)
    runner = _tagged(root)
    runner.responses["pytest"] = _full_then_alone(HOST_FAILURE, PASSED_ALONE)

    code, summary, _, _ = _cut(root, runner=runner, selector=FakeSelector(_selection()))

    assert code == 0, summary["reason"]
    full, rerun = runner.argv_of("pytest")
    assert RATCHET in full
    scratch = root / ".scratch" / "release" / VERSION
    assert rerun == (
        "python",
        "-m",
        "pytest",
        "-q",
        "-rfE",
        PYTEST_TIMEOUT,
        *HANG_OPTIONS,
        "-n",
        "0",
        NO_RESTART,
        # NF-2026-01131: a record of its own, never the progress record a rerun resumes from.
        "-p",
        PROGRESS_PLUGIN,
        f"{PROGRESS_OPTION}={scratch / 'host_tests_rerun_inflight.jsonl'}",
        f"--basetemp={scratch / 'br'}",
        HOST_NODE,
    )


def _stale(root: Path) -> tuple[FakeRunner, FakeSelector, tuple[str, ...]]:
    _write(root / IMPACT_MODULE, "def alpha():\n    return 2\n")
    return _tagged(root), FakeSelector(_selection()), ()


def _unmapped(root: Path) -> tuple[FakeRunner, FakeSelector, tuple[str, ...]]:
    _write(root / "src" / "aiworkhub" / "beta.py", "BETA = 1\n")
    changed = (IMPACT_MODULE, "src/aiworkhub/beta.py")
    return _tagged(root), FakeSelector(_selection(changed=changed)), ()


def _map_missing(root: Path) -> tuple[FakeRunner, FakeSelector, tuple[str, ...]]:
    _, impact = release_cut._impact_modules()
    (impact.map_directory(root) / impact.MAP_FILE_NAME).unlink()
    return _tagged(root), FakeSelector(_selection()), ()


def _full_suite_flag(root: Path) -> tuple[FakeRunner, FakeSelector, tuple[str, ...]]:
    return _tagged(root), FakeSelector(_selection()), ("--full-suite",)


def _no_tag(root: Path) -> tuple[FakeRunner, FakeSelector, tuple[str, ...]]:
    return FakeRunner(root), FakeSelector(_selection()), ()


def _selector_raises(root: Path) -> tuple[FakeRunner, FakeSelector, tuple[str, ...]]:
    return _tagged(root), FakeSelector(error=RuntimeError("git diff failed")), ()


def _selector_full_suite(root: Path) -> tuple[FakeRunner, FakeSelector, tuple[str, ...]]:
    return _tagged(root), FakeSelector(_selection(full=("global_invalidator:conftest.py",))), ()


def _metadata_full_suite(root: Path) -> tuple[FakeRunner, FakeSelector, tuple[str, ...]]:
    changelog = root / "CHANGELOG.md"
    text = changelog.read_text(encoding="utf-8")
    marked = text.replace("- One release cut script.", "- One release cut script; full_suite_required.")
    _write(changelog, marked)
    return _tagged(root), FakeSelector(_selection()), ()


@pytest.mark.parametrize(
    ("arrange", "reason", "base", "selected"),
    [
        (_stale, f"impact_map_stale:{IMPACT_MODULE}", IMPACT_BASE, True),
        (_unmapped, "impact_map_unmapped:src/aiworkhub/beta.py", IMPACT_BASE, True),
        (_map_missing, "impact_map_unavailable:map_missing", IMPACT_BASE, True),
        (_full_suite_flag, "full_suite_flag", None, False),
        (_no_tag, "no_previous_tag", None, False),
        (_selector_raises, "selector_failed:RuntimeError", IMPACT_BASE, True),
        (
            _selector_full_suite,
            "selector_full_suite:global_invalidator:conftest.py",
            IMPACT_BASE,
            True,
        ),
        (_metadata_full_suite, "release_metadata_full_suite_required", None, False),
    ],
    ids=[
        "stale_map",
        "unmapped_path",
        "map_missing",
        "full_suite_flag",
        "no_tag",
        "selector_raises",
        "selector_full_suite",
        "metadata_full_suite_required",
    ],
)
def test_every_unknown_falls_back_to_the_whole_suite_on_host_and_wsl(
    tmp_path: Path, arrange: Any, reason: str, base: str | None, selected: bool
) -> None:
    root = _impact_repo(tmp_path)
    runner, selector, flags = arrange(root)

    code, summary, _, _ = _cut(root, *flags, runner=runner, selector=selector)

    assert code == 0, summary["reason"]
    host, wsl = _suite_targets(runner)
    assert host == wsl == ["tests"]
    assert bool(selector.calls) == selected
    assert summary["test_selection"] == {
        "lane": "full_suite",
        "base_tag": base,
        "selected_count": None,
        "fallback_reason": reason,
    }


def test_a_dry_run_decides_no_lane_and_its_plan_names_the_narrowing(tmp_path: Path) -> None:
    root = _impact_repo(tmp_path)
    selector = FakeSelector(_selection())

    code, summary, lines, runner = _cut(root, "--dry-run", runner=_tagged(root), selector=selector)

    assert code == 0, summary["reason"]
    assert runner.labels == _with_key_scan(READ_ONLY) and selector.calls == []
    assert summary["test_selection"]["lane"] is None
    (plan,) = [line for line in lines if line.startswith("plan    host_tests")]
    assert "test-impact selection since the last v* tag" in plan


def test_only_the_whole_suite_host_run_loads_the_test_impact_recorder(tmp_path: Path) -> None:
    """NF-2026-02314: the whole-suite host run records the map the next cut narrows with.

    Nothing loaded the recorder, so every cut found no map and ran the whole suite. The
    narrowed run and each serial rerun leave the plugin out, as the WSL suite does.
    """

    release_cut._impact_modules()  # src/ on sys.path when the interpreter has no aiworkhub
    recorder = importlib.import_module(release_cut.TEST_IMPACT_RECORDER_PLUGIN)
    assert release_cut.TEST_IMPACT_RECORDER_PLUGIN == RECORDER_PLUGIN
    assert f"-p {RECORDER_PLUGIN}" in (recorder.__doc__ or "")

    # No map, so the whole suite: its run loads the recorder, while the serial rerun of
    # its failed node and the WSL suite do not.
    root = _impact_repo(tmp_path / "full")
    runner, selector, _ = _map_missing(root)
    runner.responses["pytest"] = _full_then_alone(HOST_FAILURE, PASSED_ALONE)
    code, summary, _, _ = _cut(root, runner=runner, selector=selector)
    assert code == 0, summary["reason"]
    assert summary["test_selection"]["lane"] == "full_suite"
    full, rerun = runner.argv_of("pytest")
    plugin = full.index("-p")
    assert full[plugin : plugin + 2] == ("-p", RECORDER_PLUGIN) and full[-1] == "tests"
    # NF-2026-01131: the rerun loads the progress plugin alone, which every run loads.
    assert _plugins(rerun) == [PROGRESS_PLUGIN] and rerun[-1] == HOST_NODE
    (suite,) = runner.argv_of("wsl pytest")
    assert RECORDER_PLUGIN not in _guarded(suite)[1]

    # A fresh map narrows the lane: neither the narrowed run nor its rerun loads it.
    root = _impact_repo(tmp_path / "narrowed")
    runner = _tagged(root)
    runner.responses["pytest"] = _full_then_alone(HOST_FAILURE, PASSED_ALONE)
    code, summary, _, _ = _cut(root, runner=runner, selector=FakeSelector(_selection()))
    assert code == 0, summary["reason"]
    assert summary["test_selection"]["lane"] == "impact_map"
    narrowed, rerun = runner.argv_of("pytest")
    assert RATCHET in narrowed and "tests" not in narrowed
    for argv in (narrowed, rerun):
        assert _plugins(argv) == [PROGRESS_PLUGIN] and RECORDER_PLUGIN not in argv

    # The plan names the whole-suite command with the plugin and the WSL one without it.
    code, summary, lines, _ = _cut(_repo(tmp_path / "dry"), "--dry-run")
    assert code == 0, summary["reason"]
    plan = {line.split()[1].rstrip(":"): line for line in lines if line.startswith("plan ")}
    assert f"{PYTEST_TIMEOUT} {HANG} -p {RECORDER_PLUGIN} -n 12 " in plan["host_tests"]
    assert RECORDER_PLUGIN not in plan["wsl_tests"]


def _git_blobs(
    monkeypatch: pytest.MonkeyPatch, revs: dict[str, dict[str, bytes]]
) -> list[tuple[str, tuple[str, ...]]]:
    """Answer ``read_blobs(root, rev, paths)`` from ``revs``; returns the recorded calls.

    A path its rev does not list has no blob there; a rev not listed cannot be read.
    """

    _, impact = release_cut._impact_modules()
    calls: list[tuple[str, tuple[str, ...]]] = []

    def read_blobs(_root: Path, rev: str, paths: Sequence[str]) -> dict[str, bytes | None]:
        calls.append((rev, tuple(paths)))
        if rev not in revs:
            raise impact.SelectionError(f"git_failed:cat-file:128:{rev}")
        return {path: revs[rev].get(path) for path in paths}

    monkeypatch.setattr(impact, "read_blobs", read_blobs)
    return calls


def _full_suite_with(summary: dict[str, Any], runner: FakeRunner, reason: str) -> None:
    host, wsl = _suite_targets(runner)
    assert host == wsl == ["tests"]
    assert summary["test_selection"] == {
        "lane": "full_suite",
        "base_tag": IMPACT_BASE,
        "selected_count": None,
        "fallback_reason": reason,
    }


def test_a_stale_non_generated_path_matching_head_still_runs_the_whole_suite(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _impact_repo(tmp_path)
    recorded = (root / IMPACT_MODULE).read_bytes()
    _write(root / IMPACT_MODULE, "def alpha():\n    return 2\n")
    # HEAD holds exactly the bytes the map recorded: only generated files may use that.
    revs = {IMPACT_BASE: {IMPACT_MODULE: b"at the tag\n"}, "HEAD": {IMPACT_MODULE: recorded}}
    calls = _git_blobs(monkeypatch, revs)

    code, summary, _, runner = _cut(root, runner=_tagged(root), selector=FakeSelector(_selection()))

    assert code == 0, summary["reason"]
    _full_suite_with(summary, runner, f"impact_map_stale:{IMPACT_MODULE}")
    assert all(IMPACT_MODULE not in paths for rev, paths in calls if rev == "HEAD")


def test_a_generated_file_the_bump_rewrote_keeps_the_impact_lane_on_a_head_match(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _impact_repo(tmp_path)
    _, impact = release_cut._impact_modules()
    generated = release_metadata.CANONICAL_VERSION_FILE
    before_bump = (root / generated).read_bytes()
    map_file = impact.map_directory(root) / impact.MAP_FILE_NAME
    payload = json.loads(map_file.read_text(encoding="utf-8"))
    payload["digests"][generated] = impact.content_digest(before_bump)
    _write(map_file, json.dumps(payload))
    # Edited since the tag, so neither the bump alone nor the base's bytes can relax it.
    revs = {IMPACT_BASE: {generated: b"at the tag\n"}, "HEAD": {generated: before_bump}}
    calls = _git_blobs(monkeypatch, revs)
    selector = FakeSelector(_selection(changed=(IMPACT_MODULE, generated)))

    code, summary, _, runner = _cut(root, runner=_tagged(root), selector=selector)

    assert code == 0, summary["reason"]
    # The bump rewrote the file in the working tree, so only HEAD's bytes could match.
    assert (root / generated).read_bytes() != before_bump
    assert ("HEAD", tuple(BUMPED)) in calls
    host, wsl = _suite_targets(runner)
    assert host == wsl and RATCHET in host and "tests" not in host
    assert summary["test_selection"]["lane"] == "impact_map"
    assert summary["test_selection"]["fallback_reason"] is None


def test_a_generated_file_whose_head_bytes_differ_from_the_map_runs_the_whole_suite(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _impact_repo(tmp_path)
    _, impact = release_cut._impact_modules()
    generated = release_metadata.CANONICAL_VERSION_FILE
    map_file = impact.map_directory(root) / impact.MAP_FILE_NAME
    payload = json.loads(map_file.read_text(encoding="utf-8"))
    payload["digests"][generated] = impact.content_digest(b"recorded elsewhere\n")
    _write(map_file, json.dumps(payload))
    # Edited since the tag, so not the bump alone, and the map holds neither version.
    at_head = {generated: (root / generated).read_bytes()}
    _git_blobs(monkeypatch, {IMPACT_BASE: {generated: b"at the tag\n"}, "HEAD": at_head})
    selector = FakeSelector(_selection(changed=(IMPACT_MODULE, generated)))

    code, summary, _, runner = _cut(root, runner=_tagged(root), selector=selector)

    assert code == 0, summary["reason"]
    _full_suite_with(summary, runner, f"impact_map_stale:{generated}")


def test_an_unchanged_mapped_file_with_other_bytes_runs_the_whole_suite(
    tmp_path: Path,
) -> None:
    root = _impact_repo(tmp_path)
    _, impact = release_cut._impact_modules()
    dependency = "src/aiworkhub/gamma.py"
    _write(root / dependency, "GAMMA = 1\n")
    map_file = impact.map_directory(root) / impact.MAP_FILE_NAME
    payload = json.loads(map_file.read_text(encoding="utf-8"))
    payload["digests"][dependency] = impact.content_digest((root / dependency).read_bytes())
    _write(map_file, json.dumps(payload))
    _write(root / dependency, "GAMMA = 2\n")

    code, summary, _, runner = _cut(root, runner=_tagged(root), selector=FakeSelector(_selection()))

    assert code == 0, summary["reason"]
    _full_suite_with(summary, runner, f"impact_map_stale_dependency:{dependency}")


# -- the map describes the last tag, which every real release changes (NF-2026-02335) ---


def _record(root: Path, path: str, data: bytes | None) -> None:
    """Make the map record ``path`` with ``data``'s digest; None is an absent file's."""

    _, impact = release_cut._impact_modules()
    map_file = impact.map_directory(root) / impact.MAP_FILE_NAME
    payload = json.loads(map_file.read_text(encoding="utf-8"))
    payload["digests"][path] = impact.content_digest(data)
    _write(map_file, json.dumps(payload))


def _narrowed_with(summary: dict[str, Any], runner: FakeRunner) -> None:
    neighbours, _ = release_cut._impact_modules()
    host, wsl = _suite_targets(runner)
    assert summary["test_selection"]["fallback_reason"] is None
    assert summary["test_selection"]["lane"] == "impact_map"
    assert host == wsl and set(host) == {IMPACT_NODE, *neighbours.INVARIANT_TESTS}


@pytest.mark.parametrize("now", ["def alpha():\n    return 2\n", None], ids=["edited", "deleted"])
def test_a_changed_path_the_map_records_as_the_base_tag_holds_it_narrows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, now: str | None
) -> None:
    root = _impact_repo(tmp_path)
    at_tag = (root / IMPACT_MODULE).read_bytes()
    if now is None:
        (root / IMPACT_MODULE).unlink()
    else:
        _write(root / IMPACT_MODULE, now)
    # The map's digest ignores line endings, so the tag's blob may differ in those.
    crlf = at_tag.replace(b"\n", b"\r\n")
    calls = _git_blobs(monkeypatch, {IMPACT_BASE: {IMPACT_MODULE: crlf}, "HEAD": {}})

    code, summary, _, runner = _cut(root, runner=_tagged(root), selector=FakeSelector(_selection()))

    assert code == 0, summary["reason"]
    _narrowed_with(summary, runner)
    assert (IMPACT_BASE, (IMPACT_MODULE,)) in calls


@pytest.mark.parametrize(
    ("recorded", "revs"),
    [
        (
            b"recorded\n",
            {IMPACT_BASE: {IMPACT_MODULE: b"at the tag\n"}, "HEAD": {IMPACT_MODULE: b"at HEAD\n"}},
        ),
        (b"recorded\n", {}),
        # No blob at the tag is no match, also for a path the map recorded as absent.
        (None, {IMPACT_BASE: {}, "HEAD": {}}),
    ],
    ids=["neither_base_nor_head", "base_unreadable", "no_blob_at_base"],
)
def test_a_changed_path_matching_neither_base_nor_head_runs_the_whole_suite(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    recorded: bytes | None,
    revs: dict[str, dict[str, bytes]],
) -> None:
    root = _impact_repo(tmp_path)
    _record(root, IMPACT_MODULE, recorded)
    _git_blobs(monkeypatch, revs)

    code, summary, _, runner = _cut(root, runner=_tagged(root), selector=FakeSelector(_selection()))

    assert code == 0, summary["reason"]
    _full_suite_with(summary, runner, f"impact_map_stale:{IMPACT_MODULE}")


@pytest.mark.parametrize("generated", sorted(BUMPED))
def test_an_unmapped_file_the_bump_rewrote_does_not_force_the_whole_suite(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, generated: str
) -> None:
    root = _impact_repo(tmp_path)
    _git_blobs(monkeypatch, {})  # no rev is readable: being a bumped file is enough
    selector = FakeSelector(_selection(changed=(IMPACT_MODULE, generated)))

    code, summary, _, runner = _cut(root, runner=_tagged(root), selector=selector)

    assert code == 0, summary["reason"]
    _narrowed_with(summary, runner)


def test_files_only_the_bump_changed_do_not_force_the_whole_suite_under_an_older_map(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _impact_repo(tmp_path)
    at_tag = {path: (root / path).read_bytes() for path in BUMPED}
    # A narrowed cut records no map, so this one is a tag older than the base.
    for path in BUMPED:
        _record(root, path, b"recorded one tag earlier\n")
    _git_blobs(monkeypatch, {IMPACT_BASE: at_tag, "HEAD": at_tag})
    selector = FakeSelector(_selection(changed=(IMPACT_MODULE, *BUMPED)))

    code, summary, _, runner = _cut(root, runner=_tagged(root), selector=selector)

    assert code == 0, summary["reason"]
    _narrowed_with(summary, runner)


@pytest.mark.parametrize("edited", [False, True], ids=["bump_alone", "edited_since_the_tag"])
def test_only_a_bump_alone_leaves_the_version_file_out_of_the_selectors_diff(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, edited: bool
) -> None:
    root = _impact_repo(tmp_path)
    _, impact = release_cut._impact_modules()
    version_file = release_metadata.CANONICAL_VERSION_FILE
    at_head = (root / version_file).read_bytes()
    at_tag = b"before a commit edited it\n" if edited else at_head
    _record(root, version_file, at_head)
    _git_blobs(monkeypatch, {IMPACT_BASE: {version_file: at_tag}, "HEAD": {version_file: at_head}})
    asked: list[tuple[str, ...]] = []

    def select_tests(_root: Path, _base: str, *, paths: Sequence[str] = ()) -> Any:
        asked.append(tuple(paths))
        return _selection(changed=(IMPACT_MODULE, *(() if paths else (version_file,))))

    monkeypatch.setattr(impact, "select_tests", select_tests)

    code, summary, _, runner = _cut(root, runner=_tagged(root))

    assert code == 0, summary["reason"]
    assert asked == [() if edited else (".", f":(exclude){version_file}")]
    # Left out of the diff, it still counts as changed and is no stale dependency.
    _narrowed_with(summary, runner)


@pytest.mark.parametrize("mapped", [True, False], ids=["stale", "unmapped"])
@pytest.mark.parametrize("document", sorted(release_metadata.RELEASE_DOCUMENTS))
def test_a_changed_release_document_does_not_force_the_whole_suite(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, document: str, mapped: bool
) -> None:
    root = _impact_repo(tmp_path)
    if mapped:
        _record(root, document, b"recorded before the release notes\n")
    _git_blobs(monkeypatch, {})
    selector = FakeSelector(_selection(changed=(IMPACT_MODULE, document)))

    code, summary, _, runner = _cut(root, runner=_tagged(root), selector=selector)

    assert code == 0, summary["reason"]
    _narrowed_with(summary, runner)


def test_an_unchanged_stale_release_document_is_still_a_stale_dependency(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _impact_repo(tmp_path)
    document = sorted(release_metadata.RELEASE_DOCUMENTS)[0]
    _record(root, document, b"recorded elsewhere\n")
    _git_blobs(monkeypatch, {})

    code, summary, _, runner = _cut(root, runner=_tagged(root), selector=FakeSelector(_selection()))

    assert code == 0, summary["reason"]
    _full_suite_with(summary, runner, f"impact_map_stale_dependency:{document}")


# Real git, which cannot read its cwd in the AppContainer validation lane (NF-2026-01044).
@pytest.mark.usefixtures("native_git_cwd_or_skip")
def test_a_real_release_diff_narrows_past_the_bump_and_the_release_documents(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The real selector over real git: a map of the tag, then code, notes and the bump.

    tests/conftest.py imports aiworkhub, whose package imports _version, so with the
    bump's literal in its diff the selector picks every test file, the unrelated one too.
    """

    if shutil.which("git") is None:
        pytest.skip("git is not on PATH")
    for key in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE"):
        monkeypatch.delenv(key, raising=False)
    root = _impact_repo(tmp_path)
    _, impact = release_cut._impact_modules()
    unrelated = "tests/test_unrelated.py"
    _write(root / unrelated, "def test_unrelated():\n    pass\n")
    _write(root / "src" / "aiworkhub" / "__init__.py", "from ._version import __version__\n")
    _write(root / "tests" / "conftest.py", "def seat():\n    from aiworkhub import alpha\n")
    _write(root / ".gitignore", ".aiworkhub/\n.scratch/\n")

    def git(*args: str) -> None:
        identity = ("-c", "user.name=release", "-c", "user.email=release@localhost")
        unsigned = ("-c", "commit.gpgsign=false", "-c", "tag.gpgsign=false")
        settings = (*unsigned, "-c", "core.autocrlf=false")
        argv = ["git", *identity, *settings, *args]
        done = release_cut.run_subprocess(argv, cwd=root, timeout=120)
        assert done.returncode == 0, done.output

    git("init", "--quiet")
    git("add", "-A")
    git("commit", "--quiet", "-m", "the tagged release")
    git("tag", IMPACT_BASE)
    row = {"reads": [], "children": [], "incomplete": 0}
    recorded = (IMPACT_MODULE, IMPACT_TEST, unrelated, "README.md", "server.json")
    payload = {
        "schema_id": impact.SCHEMA_ID,
        "objects": [f"{IMPACT_MODULE}::alpha"],
        "tests": {
            IMPACT_NODE: {**row, "file": IMPACT_TEST, "code": [0]},
            f"{unrelated}::test_unrelated": {**row, "file": unrelated, "code": []},
        },
        "digests": {path: impact.content_digest((root / path).read_bytes()) for path in recorded},
        "import_time": [],
        "import_reads": {},
    }
    _write(impact.map_directory(root) / impact.MAP_FILE_NAME, json.dumps(payload))
    _write(root / IMPACT_MODULE, "def alpha():\n    return 2\n")
    readme = (root / "README.md").read_text(encoding="utf-8")
    _write(root / "README.md", f"{readme}- A faster cut.\n")
    git("add", "-A")
    git("commit", "--quiet", "-m", "what the release changes")

    code, summary, _, runner = _cut(root, runner=_tagged(root))

    assert code == 0, summary["reason"]
    _narrowed_with(summary, runner)


# -- a stuck test fails instead of hanging the cut (NF-2026-02297) ----------------------


def test_both_suites_and_their_serial_reruns_pass_the_per_test_timeout(tmp_path: Path) -> None:
    """The 0.13.3 cut hung ~55 min on one test; with --timeout that test fails with its stack."""

    root = _repo(tmp_path / "cut")
    runner = FakeRunner(
        root,
        {
            "pytest": _full_then_alone(HOST_FAILURE, PASSED_ALONE),
            "wsl pytest": _full_then_alone(WSL_FAILURE, PASSED_ALONE),
        },
    )

    code, summary, _, _ = _cut(root, runner=runner)

    assert code == 0, summary["reason"]
    assert PYTEST_TIMEOUT == f"--timeout={release_cut.PYTEST_TIMEOUT_SECONDS}"
    host = [list(argv) for argv in runner.argv_of("pytest")]
    wsl = [_guarded(argv)[1] for argv in runner.argv_of("wsl pytest")]
    # The full run and the serial rerun of each suite each pass the limit once, as an
    # option ahead of the basetemp and the targets, so it is never read as a node id.
    assert len(host) == len(wsl) == 2
    for argv in (*host, *wsl):
        basetemp = next(i for i, token in enumerate(argv) if token.startswith("--basetemp="))
        assert argv.count(PYTEST_TIMEOUT) == 1 and argv.index(PYTEST_TIMEOUT) < basetemp
        # NF-2026-01097: and the faulthandler options right after it, ahead of the basetemp.
        after = argv.index(PYTEST_TIMEOUT) + 1
        assert argv[after : after + len(HANG_OPTIONS)] == list(HANG_OPTIONS)
        assert after + len(HANG_OPTIONS) <= basetemp
        # NF-2026-01147: and, right after the worker count, no restart of a crashed worker.
        assert argv.count(NO_RESTART) == 1 and argv[argv.index("-n") + 2] == NO_RESTART
    # The WSL interpreter is asked for the plugin before the cut changes anything.
    (preflight,) = [call.argv for call in runner.calls if call.argv[:2] == ("wsl", "--cd")]
    assert preflight[-1] == WSL_IMPORT_PROBE
    # --dry-run's plan names the same commands.
    code, summary, lines, _ = _cut(_repo(tmp_path / "dry"), "--dry-run")
    assert code == 0, summary["reason"]
    plan = {line.split()[1].rstrip(":"): line for line in lines if line.startswith("plan ")}
    assert PYTEST_TIMEOUT in plan["host_tests"] and PYTEST_TIMEOUT in plan["wsl_tests"]
    assert f"{PYTEST_TIMEOUT} {HANG} " in plan["host_tests"]
    assert f"{PYTEST_TIMEOUT} {HANG} " in plan["wsl_tests"]
    # NF-2026-01147: and both name, right after the worker count, no restart of a worker.
    assert f" -n 12 {NO_RESTART} " in plan["host_tests"]
    assert f" -n 12 {NO_RESTART} " in plan["wsl_tests"]


def test_the_real_host_flushes_every_line_it_prints(monkeypatch: pytest.MonkeyPatch) -> None:
    """Redirected stdout is block-buffered: the 0.13.3 cut's log stayed empty while it hung."""

    class Recorder(io.StringIO):
        """A stdout that keeps what it had been given each time it was flushed."""

        def __init__(self) -> None:
            super().__init__()
            self.flushed: list[str] = []

        def flush(self) -> None:
            self.flushed.append(self.getvalue())
            super().flush()

    stdout = Recorder()
    monkeypatch.setattr(sys, "stdout", stdout)
    out = release_cut.Host.current().out

    out("run     host_tests: python -m pytest")
    out("ok      host_tests: 12 passed")

    # Each line was flushed as it was printed, before the next one.
    assert stdout.flushed == [
        "run     host_tests: python -m pytest\n",
        "run     host_tests: python -m pytest\nok      host_tests: 12 passed\n",
    ]


# -- the narrowing base is a release tag, never a hold or rc tag (NF-2026-02343) --------

RELEASE_BASE = "v0.13.8"
# v* tags that are no release: at least one for each glob the describe skips a tag by.
NOT_RELEASES = ("v0.13.9/hold", "v0.13.10-rc1", "v0.13.9.1", "v0.13", "v0.13.09", "v00.13.9")


def _cut_in(root: Path, runner: Any, env: dict[str, str]) -> Any:
    """A cut of VERSION in ``root`` whose commands go to ``runner``; no step has run."""

    host = release_cut.Host(
        root=root,
        runner=runner,
        python=sys.executable,
        cpu_count=1,
        env=env,
        is_windows=False,
        out=lambda line: None,
    )
    return release_cut.ReleaseCut(release_cut.Options(VERSION), host)


# Real git, which cannot read its cwd in the AppContainer validation lane (NF-2026-01044).
@pytest.mark.usefixtures("native_git_cwd_or_skip")
@pytest.mark.parametrize("nearer", NOT_RELEASES)
def test_the_last_release_tag_is_the_nearest_semver_tag_behind_a_nearer_other_tag(
    tmp_path: Path, nearer: str
) -> None:
    """v0.13.9/hold, nearer on HEAD's first parent than v0.13.8, was the narrowing base.

    Real git, so its describe proves the globs skip the nearer tag: a base after the
    release leaves out every change between the release and that tag.
    """

    if shutil.which("git") is None:
        pytest.skip("git is not on PATH")
    # Only this repository's git: an inherited GIT_DIR must not redirect these commands.
    env = {key: value for key, value in os.environ.items() if not key.upper().startswith("GIT_")}
    root = tmp_path / "repo"
    _write(root / "notes.txt", "the release\n")
    cut = _cut_in(root, release_cut.run_subprocess, env)
    identity = ("-c", "user.name=release", "-c", "user.email=release@localhost")
    unsigned = ("-c", "commit.gpgsign=false", "-c", "tag.gpgsign=false")
    for args in (
        ("init", "--quiet"),
        ("add", "notes.txt"),
        ("commit", "--quiet", "-m", "the release"),
        ("tag", RELEASE_BASE),
        ("commit", "--quiet", "--allow-empty", "-m", "held"),
        ("tag", nearer),
        ("commit", "--quiet", "--allow-empty", "-m", "what the next release changes"),
    ):
        done = cut._git(*identity, *unsigned, "-c", "core.autocrlf=false", *args)
        assert done.returncode == 0, done.output

    assert cut._last_release_tag() == RELEASE_BASE
    # Only with no release tag left on the first parent is there no base.
    deleted = cut._git("tag", "--delete", RELEASE_BASE)
    assert deleted.returncode == 0, deleted.output
    assert cut._last_release_tag() is None


@pytest.mark.parametrize("answer", [*NOT_RELEASES, "0.13.8", "V0.13.8", TAG])
def test_a_describe_answer_that_is_no_semver_release_tag_is_no_base(
    tmp_path: Path, answer: str
) -> None:
    """git applies the globs; whatever it answers is checked against the release triple too."""

    runner = FakeRunner(tmp_path, {"git describe": Completed(0, f"{answer}\n")})
    cut = _cut_in(tmp_path, runner, {})

    assert cut._last_release_tag() is None
    runner.responses["git describe"] = Completed(0, f"{RELEASE_BASE}\n")
    assert cut._last_release_tag() == RELEASE_BASE
    assert runner.argv_of("git describe") == [DESCRIBE, DESCRIBE]


# -- a tracked store never goes backwards silently (shared_store_guard) ---------------------

NEEDFIX_STORE = ".aiworkhub/tasking/needfix.sqlite"
MEMORY_STORE = ".aiworkhub/memory/memory.sqlite"


def _store(root: Path, relative: str, table: str, ids: list[str]) -> None:
    """A small real sqlite store at ``relative`` holding exactly ``ids``."""

    import sqlite3
    from contextlib import closing

    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(path)) as conn:
        conn.execute(f"CREATE TABLE IF NOT EXISTS {table} (id TEXT PRIMARY KEY, updated_at TEXT)")
        conn.execute(f"DELETE FROM {table}")
        conn.executemany(f"INSERT INTO {table} VALUES (?, '2026-11-01T00:00:00Z')", [(i,) for i in ids])
        conn.commit()


def _rows(root: Path, relative: str) -> int:
    guard = release_cut._src_module("aiworkhub.shared_store_guard")
    return guard.measure(root / relative)["row_count"]


def _seed_stores(root: Path) -> None:
    _store(root, NEEDFIX_STORE, "needfix", [f"NF-2026-{n:05d}" for n in (1, 2, 3, 4)])
    _store(root, MEMORY_STORE, "memories", ["m1", "m2"])


def test_a_cut_snapshots_the_stores_first_and_a_healthy_check_passes_after_the_tag(
    tmp_path: Path,
) -> None:
    root = _repo(tmp_path)
    _seed_stores(root)

    code, summary, _, _ = _cut(root)

    assert code == 0, summary["reason"]
    statuses = _statuses(summary)
    assert statuses["store_snapshot"] == statuses["store_check"] == "ok"
    (snapshot,) = (root / ".aiworkhub" / "runtime" / "store_snapshots").iterdir()
    assert (snapshot / "sentinel.json").is_file() and (snapshot / "needfix.sqlite").is_file()
    assert summary["steps"][STEP_ORDER.index("store_snapshot")]["detail"].startswith("2 of 4")


def test_a_store_replaced_by_an_older_copy_during_the_cut_is_restored_and_fails_the_cut(
    tmp_path: Path,
) -> None:
    root = _repo(tmp_path)
    _seed_stores(root)

    def replace_with_the_committed_blob(_call: Call) -> None:
        # What the 2026-11-26 incident did: the live store is overwritten by an older file.
        _store(root, NEEDFIX_STORE, "needfix", ["NF-2026-00001", "NF-2026-00002"])

    runner = FakeRunner(root, {"receipt record": replace_with_the_committed_blob})

    code, summary, _, _ = _cut(root, runner=runner)

    assert code == 1 and summary["failed_step"] == "store_check"
    reason = summary["reason"]
    assert NEEDFIX_STORE in reason and "rows 4 -> 2" in reason
    assert "NF-2026-00004 -> NF-2026-00002" in reason and "restored" in reason
    assert MEMORY_STORE not in reason  # the untouched store is not named
    # The rows are back: restored through the backup API, so the cut's failure loses none.
    assert _rows(root, NEEDFIX_STORE) == 4 and _rows(root, MEMORY_STORE) == 2
    statuses = _statuses(summary)
    # NF-2026-03197: store_check runs before the push and the tag, so neither ran.
    assert statuses["receipt"] == "ok" and statuses["tag"] == statuses["push"] == "not_run"
    assert "continue at store_check" in summary["recovery"]
    assert f"tag {TAG}" not in summary["recovery"]


def test_a_store_that_already_lost_rows_since_the_last_snapshot_stops_the_cut_first(
    tmp_path: Path,
) -> None:
    root = _repo(tmp_path)
    _seed_stores(root)
    guard = release_cut._src_module("aiworkhub.shared_store_guard")
    guard.snapshot(root)
    _store(root, MEMORY_STORE, "memories", ["m1"])

    code, summary, _, runner = _cut(root)

    assert code == 1 and summary["failed_step"] == "store_snapshot"
    assert MEMORY_STORE in summary["reason"] and "rows 2 -> 1" in summary["reason"]
    # Refused before anything else changed: nothing past the read-only preflight ran.
    assert runner.labels == READ_ONLY_BEFORE_PRIVATE_NAMES
    assert _statuses(summary)["bump"] == "not_run"
    assert summary["recovery"] is None


def test_a_dry_run_copies_no_store_and_checks_only(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    _seed_stores(root)

    code, summary, lines, _ = _cut(root, "--dry-run")

    assert code == 0, summary["reason"]
    assert not (root / ".aiworkhub" / "runtime").exists()
    assert "nothing copied" in summary["steps"][STEP_ORDER.index("store_snapshot")]["detail"]
    assert any(line.startswith("plan    store_check") for line in lines)


def test_a_cut_that_fails_before_store_check_still_checks_and_restores_the_stores(
    tmp_path: Path,
) -> None:
    root = _repo(tmp_path)
    _seed_stores(root)

    def replace_with_the_committed_blob(_call: Call) -> None:
        _store(root, NEEDFIX_STORE, "needfix", ["NF-2026-00001", "NF-2026-00002"])

    runner = FakeRunner(
        root,
        {
            "git commit": replace_with_the_committed_blob,
            "receipt record": Completed(2, "", "vsix not found\n"),
        },
    )

    code, summary, lines, _ = _cut(root, runner=runner)

    assert code == 1 and summary["failed_step"] == "receipt"
    assert _statuses(summary)["store_check"] == "not_run"
    recovery = summary["recovery"]
    assert NEEDFIX_STORE in recovery and "rows 4 -> 2" in recovery and "restored" in recovery
    assert lines[-2] == f"recovery: {recovery}"
    assert _rows(root, NEEDFIX_STORE) == 4


def test_a_cut_that_fails_with_healthy_stores_adds_nothing_to_its_recovery(
    tmp_path: Path,
) -> None:
    root = _repo(tmp_path)
    _seed_stores(root)
    runner = FakeRunner(root, {"receipt record": Completed(2, "", "vsix not found\n")})

    code, summary, _, _ = _cut(root, runner=runner)

    assert code == 1 and summary["failed_step"] == "receipt"
    assert "shared store" not in summary["recovery"]


# -- the first_contact replays (NF-2026-03112) ---------------------------------

BASELINES = "scripts/first_contact_baselines"
SOURCES = ".aiworkhub/runtime/first_contact/sources"
CLONE_URL = "https://example.invalid/org/py-x"
SCRATCH = f".scratch/release/{VERSION}"


def _baseline_text(corpus_id: str | None = "py-x", **overrides: Any) -> str:
    artifact: dict[str, Any] = {
        "schema_id": "aiworkhub.first_contact.v1",
        "run_id": "20260101T000000Z-aaaaaaaa",
        "aiworkhub_revision": "a" * 40,
        "corpus_id": corpus_id,
        "repository_url": CLONE_URL,
        "repository_revision": "b" * 40,
        "steps": [
            {"name": "clean_room", "state": "pass", "reason": "", "elapsed_seconds": 1.0, "facts": {}}
        ],
    }
    artifact.update(overrides)
    return json.dumps(artifact)


def _with_baselines(root: Path, *corpus_ids: str, clones: bool = True) -> Path:
    """Tracked baselines under ``root``, and (by default) a clone directory for each."""

    for corpus_id in corpus_ids:
        _write(root / BASELINES / f"{corpus_id}.json", _baseline_text(corpus_id))
        if clones:
            (root / SOURCES / corpus_id).mkdir(parents=True)
    return root


def _replay_result(
    root: Path, *, code: int, regressions: Sequence[str] = (), failed: Sequence[tuple[str, str]] = ()
) -> Any:
    """A canary answer that writes the artifact its --out names, as the real one does."""

    def respond(call: Call) -> Completed:
        out = root / call.argv[call.argv.index("--out") + 1]
        steps = [
            {"name": name, "state": "fail", "reason": reason, "elapsed_seconds": 0.1, "facts": {}}
            for name, reason in failed
        ]
        replay = {"regressions": list(regressions), "improvements": []}
        _write(out, json.dumps({"steps": steps, "replay": replay, "room": {"cleanup_error": ""}}))
        return Completed(code, "artifact: <out>\n", "")

    return respond


def _expect_stopped_before_the_bump(root: Path, summary: dict[str, Any], runner: FakeRunner) -> None:
    statuses = _statuses(summary)
    after = PREFLIGHT[PREFLIGHT.index("first_contact") + 1 :] + CUT
    assert {statuses[name] for name in after} == {"not_run"}
    assert summary["recovery"] is None
    assert release_metadata.canonical_version(root) == CURRENT
    assert not {"git commit", "pytest", "npm package"} & set(runner.labels)


def _expect_stopped_after_both_suites(summary: dict[str, Any], runner: FakeRunner) -> None:
    """NF-2026-03138: a failed replay lies after both suites and the commit, before the receipt."""

    statuses = _statuses(summary)
    assert statuses["host_tests"] == statuses["wsl_tests"] == statuses["commit"] == "ok"
    after = CUT[CUT.index("first_contact_replay") + 1 :]
    assert {statuses[name] for name in after} == {"not_run"}
    # NF-2026-03197: the rerun keeps HEAD as the release commit, so nothing is reset.
    assert "nothing to restore" in summary["recovery"]
    assert "git reset" not in summary["recovery"]
    assert not {"receipt record", "git tag", "git push"} & set(runner.labels)
    assert runner.labels.index("first_contact") > runner.labels.index("wsl pytest")


def test_first_contact_sits_directly_after_wsl_and_before_the_store_snapshot() -> None:
    assert tuple(STEP_ORDER) == release_cut.STEPS
    assert STEP_ORDER.index("first_contact") == STEP_ORDER.index("wsl") + 1
    assert STEP_ORDER.index("store_snapshot") == STEP_ORDER.index("first_contact") + 1
    assert "first_contact" in release_cut.PREFLIGHT_STEPS


def test_a_cut_replays_every_baseline_sorted_one_after_another_and_never_with_a_card(
    tmp_path: Path,
) -> None:
    root = _with_baselines(_repo(tmp_path), "sub-b", "py-x")

    code, summary, _, runner = _cut(root)

    assert code == 0, summary["reason"]
    assert _statuses(summary)["first_contact"] == "ok"
    assert _statuses(summary)["first_contact_replay"] == "ok"
    expected = [
        (
            "python",
            release_cut.FIRST_CONTACT_SCRIPT,
            "--replay",
            f"{BASELINES}/{corpus_id}.json",
            "--source",
            f"{SOURCES}/{corpus_id}",
            "--out",
            f"{SCRATCH}/first_contact_{corpus_id}.json",
        )
        for corpus_id in ("py-x", "sub-b")
    ]
    assert runner.argv_of("first_contact") == expected
    # No --push: the cut ends before its last command. The replays run once, after both
    # suites and before the receipt (NF-2026-03138).
    cut = list(LOCAL_CUT)  # without --push: no gh read, no push, no Release probe
    at = cut.index("receipt record")
    # Each replay first reads the release tree and its corpus clone's HEAD for the verdict key
    # (NF-2026-03193), then runs the child.
    replay = ["git rev-parse", "git -C", "first_contact"]
    assert runner.labels == cut[:at] + replay * 2 + cut[at:]
    for call in runner.calls:
        assert "--with-card" not in call.argv
        if label(call.argv) == "first_contact":
            # No fixed timeout (NF-2026-03193): the watch stops a replay that goes silent.
            assert call.cwd == root and call.timeout is None


def test_a_regressing_replay_fails_the_replay_step_naming_it_after_both_suites(
    tmp_path: Path,
) -> None:
    root = _with_baselines(_repo(tmp_path), "py-x")
    regression = "index_cold: files_seen 10 -> 9"
    runner = FakeRunner(root, {"first_contact": _replay_result(root, code=1, regressions=[regression])})

    code, summary, _, _ = _cut(root, runner=runner)

    assert code == 1 and summary["failed_step"] == "first_contact_replay"
    assert "py-x" in summary["reason"] and regression in summary["reason"]
    _expect_stopped_after_both_suites(summary, runner)


def test_a_replay_that_fails_a_step_names_the_step_and_its_reason(tmp_path: Path) -> None:
    root = _with_baselines(_repo(tmp_path), "py-x")
    runner = FakeRunner(
        root, {"first_contact": _replay_result(root, code=1, failed=[("index_cold", "ValueError: boom")])}
    )

    code, summary, _, _ = _cut(root, runner=runner)

    assert code == 1 and summary["failed_step"] == "first_contact_replay"
    assert "failed step(s): index_cold (ValueError: boom)" in summary["reason"]
    _expect_stopped_after_both_suites(summary, runner)


def test_a_replay_that_exits_non_zero_without_an_artifact_names_what_it_printed(tmp_path: Path) -> None:
    root = _with_baselines(_repo(tmp_path), "py-x")
    refused = Completed(2, "", "refused: source_not_a_git_clone\n")
    runner = FakeRunner(root, {"first_contact": refused})

    code, summary, _, _ = _cut(root, runner=runner)

    assert code == 1 and summary["failed_step"] == "first_contact_replay"
    assert "py-x" in summary["reason"] and "exited 2" in summary["reason"]
    assert "refused: source_not_a_git_clone" in summary["reason"]
    _expect_stopped_after_both_suites(summary, runner)


def test_a_replay_artifact_that_names_a_regression_fails_even_when_the_exit_code_was_zero(
    tmp_path: Path,
) -> None:
    root = _with_baselines(_repo(tmp_path), "py-x")
    regression = "index_cold: error_count 0 -> 3"
    runner = FakeRunner(root, {"first_contact": _replay_result(root, code=0, regressions=[regression])})

    code, summary, _, _ = _cut(root, runner=runner)

    assert code == 1 and summary["failed_step"] == "first_contact_replay"
    assert regression in summary["reason"]
    _expect_stopped_after_both_suites(summary, runner)


@pytest.mark.parametrize("flags", [(), ("--dry-run",)])
def test_a_missing_clone_fails_the_step_naming_the_corpus_the_url_and_the_directory(
    tmp_path: Path, flags: tuple[str, ...]
) -> None:
    root = _with_baselines(_repo(tmp_path), "py-x", clones=False)

    code, summary, _, runner = _cut(root, *flags)

    assert code == 1 and summary["failed_step"] == "first_contact"
    reason = summary["reason"]
    assert "py-x" in reason and CLONE_URL in reason and f"{SOURCES}/py-x" in reason
    # no replay ran, and nothing after the check did either
    assert runner.labels == READ_ONLY_BEFORE_PRIVATE_NAMES
    _expect_stopped_before_the_bump(root, summary, runner)


def test_a_missing_clone_of_the_second_baseline_stops_the_step_before_the_first_replay(
    tmp_path: Path,
) -> None:
    root = _with_baselines(_repo(tmp_path), "py-x")
    _write(root / BASELINES / "sub-b.json", _baseline_text("sub-b"))

    code, summary, _, runner = _cut(root)

    assert code == 1 and "sub-b" in summary["reason"]
    assert "first_contact" not in runner.labels


@pytest.mark.parametrize(
    "text",
    [
        "{not json",
        json.dumps({"schema_id": "aiworkhub.other.v1"}),
        _baseline_text(repository_revision=None),
        _baseline_text(None),
        _baseline_text("../escape"),
    ],
    ids=["not_json", "other_schema", "no_revision", "no_corpus_id", "unsafe_corpus_id"],
)
def test_a_baseline_that_cannot_be_replayed_fails_the_step_and_never_disables_it(
    tmp_path: Path, text: str
) -> None:
    root = _repo(tmp_path)
    _write(root / BASELINES / "broken.json", text)

    code, summary, _, runner = _cut(root, "--dry-run")

    assert code == 1 and summary["failed_step"] == "first_contact"
    assert "scripts/first_contact_baselines/broken.json" in summary["reason"]
    assert runner.labels == READ_ONLY_BEFORE_PRIVATE_NAMES


@pytest.mark.parametrize("empty_directory", [False, True])
def test_without_baseline_files_the_step_is_skipped_with_that_reason(
    tmp_path: Path, empty_directory: bool
) -> None:
    root = _repo(tmp_path)
    if empty_directory:
        (root / BASELINES).mkdir(parents=True)

    code, summary, _, runner = _cut(root)

    assert code == 0, summary["reason"]
    step = summary["steps"][STEP_ORDER.index("first_contact")]
    assert step["status"] == "skipped" and "no baselines" in step["detail"]
    assert "first_contact" not in runner.labels


def test_a_dry_run_only_checks_that_the_baselines_parse_and_the_clones_exist(tmp_path: Path) -> None:
    root = _with_baselines(_repo(tmp_path), "py-x", "sub-b")

    code, summary, lines, runner = _cut(root, "--dry-run")

    assert code == 0, summary["reason"]
    step = summary["steps"][STEP_ORDER.index("first_contact")]
    assert step["status"] == "ok" and "nothing replayed" in step["detail"]
    assert "py-x, sub-b" in step["detail"]
    assert runner.labels == READ_ONLY
    assert not (root / ".scratch").exists()
    assert any(line.startswith("plan    first_contact") for line in lines)


def test_skip_first_contact_skips_the_step_and_the_summary_says_so(tmp_path: Path) -> None:
    root = _with_baselines(_repo(tmp_path / "skipped"), "py-x", clones=False)

    code, summary, _, runner = _cut(root, "--skip-first-contact")

    assert code == 0, summary["reason"]
    step = summary["steps"][STEP_ORDER.index("first_contact")]
    assert step["status"] == "skipped" and step["detail"] == "--skip-first-contact"
    assert summary["skip_first_contact"] is True
    assert "first_contact" not in runner.labels

    _, planned, lines, _ = _cut(_repo(tmp_path / "plan"), "--dry-run", "--skip-first-contact")
    assert planned["skip_first_contact"] is True
    assert any("skipped: --skip-first-contact" in line for line in lines if "first_contact" in line)

    _, ordinary, _, _ = _cut(_repo(tmp_path / "ordinary"))
    assert ordinary["skip_first_contact"] is False
