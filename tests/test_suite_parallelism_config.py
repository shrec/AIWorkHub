"""NF-2026-00639: the suite must run distributed, and CI must never pass ``-n``
at a job that has not installed pytest-xdist.

The measured defect was that ``[tool.pytest.ini_options]`` declared no
``addopts`` and CI invoked pytest with no ``-n`` while pytest-xdist sat
installed and unused: a full serial run of 763.36 s where the same tree runs in
149.21 s distributed on the same host.

Contracts asserted here because breaking any one of them is silent:

* the worker count is DERIVED from the observed core count, with headroom --
  the repository rule forbids a pinned worker constant;
* every CI step that installs pytest also installs pytest-xdist. ``addopts``
  is global, so the moment ``-n`` lives in ``pyproject.toml`` a job without
  xdist fails on ``unrecognized arguments: -n`` before it runs a single test;
* NF-2026-00952: no file is exempt from the distributed run. The one special
  case (``tests/test_app_server_mux.py`` deselected and re-run with ``-n 0``)
  was retired after eight green whole-file runs at ``-n 8``;
* NF-2026-00952: the TS/JS LSP enrichment tests have a CI lane that provisions
  Node and the TypeScript language server and that FAILS when any of its tests
  skips -- the lane's guard script is read out of the workflow and executed here.
"""

from __future__ import annotations

import re
import runpy
import shlex
import sys
import textwrap
import tomllib
from pathlib import Path

import conftest
import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
PYPROJECT = REPO_ROOT / "pyproject.toml"
CI_WORKFLOW = REPO_ROOT / ".github" / "workflows" / "ci.yml"
LSP_TEST_FILE = "tests/test_source_graph_lsp_integration.py"


def _addopts() -> list[str]:
    with PYPROJECT.open("rb") as handle:
        data = tomllib.load(handle)
    raw = data["tool"]["pytest"]["ini_options"].get("addopts", "")
    return shlex.split(raw if isinstance(raw, str) else " ".join(raw))


def _ci_lines() -> list[str]:
    return CI_WORKFLOW.read_text(encoding="utf-8").splitlines()


def _code(lines: list[str]) -> list[str]:
    """The lines that are not YAML/shell comments."""
    return [line for line in lines if not line.lstrip().startswith("#")]


def _pytest_runs(lines: list[str] | None = None) -> list[str]:
    """Every ``python -m pytest`` invocation line, minus comments and --collect-only."""
    return [
        line.strip() for line in _code(_ci_lines() if lines is None else lines)
        if "python -m pytest" in line and "--collect-only" not in line
    ]


def _jobs() -> dict[str, list[str]]:
    """The workflow's ``jobs:`` mapping as {job id: the lines under it}."""
    jobs: dict[str, list[str]] = {}
    current: list[str] | None = None
    in_jobs = False
    for line in _ci_lines():
        if not in_jobs:
            in_jobs = line.rstrip() == "jobs:"
            continue
        if line and not line.startswith((" ", "#")):
            break
        match = re.fullmatch(r"  ([A-Za-z0-9_-]+):\s*", line)
        if match:
            current = jobs.setdefault(match.group(1), [])
        elif current is not None:
            current.append(line)
    return jobs


def _lsp_lane() -> list[str]:
    """The lines of the one CI job that runs the whole LSP integration test file."""
    lanes = [
        lines for lines in _jobs().values()
        if any(LSP_TEST_FILE in shlex.split(run) for run in _pytest_runs(lines))
    ]
    assert len(lanes) == 1, f"exactly one CI job must run {LSP_TEST_FILE}, found {len(lanes)}"
    return lanes[0]


def test_addopts_distributes_the_suite_without_pinning_a_worker_count() -> None:
    opts = _addopts()
    assert "-n" in opts, f"the suite must run distributed by default: addopts={opts}"
    value = opts[opts.index("-n") + 1]
    assert value == "auto", (
        f"the worker count must be derived at run time, not pinned: -n {value}"
    )


def test_distribution_keeps_a_test_file_on_one_worker() -> None:
    # loadfile is what makes the parallel run equivalent to the serial one for
    # the tests here that monkeypatch module-level state or drive daemons and
    # child processes: they interfere within a file, which loadfile keeps
    # together on one worker in file order.
    opts = _addopts()
    assert "--dist" in opts, f"the distribution mode must be explicit: addopts={opts}"
    assert opts[opts.index("--dist") + 1] == "loadfile"


def test_worker_count_is_derived_from_the_observed_cores_and_leaves_headroom(
    monkeypatch,
) -> None:
    monkeypatch.delenv("PYTEST_XDIST_AUTO_NUM_WORKERS", raising=False)
    seen: list[int] = []
    for cores, expected in ((1, 1), (2, 2), (3, 3), (4, 3), (8, 7), (16, 14), (64, 56)):
        monkeypatch.setattr(conftest, "observed_cores", lambda cores=cores: cores)
        workers = conftest.pytest_xdist_auto_num_workers(None)
        assert workers == expected, f"{cores} cores -> {workers}, expected {expected}"
        seen.append(workers)
    # Derived, not constant: the same function must answer differently for
    # different hosts, and must never claim more workers than there are cores.
    assert len(set(seen)) > 1, "a worker count that never changes is a pinned constant"
    for cores, workers in zip((1, 2, 3, 4, 8, 16, 64), seen, strict=True):
        assert workers <= cores, f"{workers} workers on {cores} cores oversubscribes"
    for cores, workers in ((4, 3), (8, 7), (16, 14), (64, 56)):
        assert workers < cores, (
            f"{cores} cores must reserve headroom for the interactive MCP server"
        )


def test_an_explicit_operator_override_is_deferred_to_xdist(monkeypatch) -> None:
    monkeypatch.setenv("PYTEST_XDIST_AUTO_NUM_WORKERS", "3")
    assert conftest.pytest_xdist_auto_num_workers(None) is None


def test_observed_cores_is_positive_and_matches_this_host() -> None:
    import os

    cores = conftest.observed_cores()
    assert cores >= 1
    if hasattr(os, "sched_getaffinity"):
        assert cores == len(os.sched_getaffinity(0))


def test_every_ci_step_that_installs_pytest_also_installs_xdist() -> None:
    # addopts is global, so a job that installs pytest without xdist dies on
    # `unrecognized arguments: -n` before running a test. This is the ordering
    # the NeedFix required: xdist in CI BEFORE anything passes -n.
    if "-n" not in _addopts():
        return
    lines = CI_WORKFLOW.read_text(encoding="utf-8").splitlines()
    installs = [
        line for line in lines
        if "pip install" in line and "pytest" in line and not line.lstrip().startswith("#")
    ]
    assert installs, "no pytest install step found in the CI workflow"
    for line in installs:
        assert "pytest-xdist" in line, (
            f"CI installs pytest without pytest-xdist while addopts passes -n: {line.strip()}"
        )


def test_no_file_is_exempt_from_the_distributed_run() -> None:
    # NF-2026-00952: tests/test_app_server_mux.py used to be deselected from the
    # distributed pass and re-run with -n 0. Eight whole-file runs at -n 8 were
    # all green (2026-12-23), so it is back in the one distributed run. This
    # reads invocation lines, not raw text, so a history comment cannot trip it;
    # it needs the distributed run to EXIST, so deleting that run cannot pass
    # vacuously; and it never requires the mux file to be on disk.
    runs = [shlex.split(line) for line in _pytest_runs()]
    assert runs, "no pytest invocation found in the CI workflow"
    deselecting = [" ".join(argv) for argv in runs if "--deselect" in argv]
    assert not deselecting, f"no CI pytest run may deselect a test: {deselecting}"
    special = [
        " ".join(argv) for argv in runs
        if any("test_app_server_mux" in part for part in argv)
    ]
    assert not special, f"the mux file runs in the distributed pass only: {special}"
    distributed = [argv for argv in runs if "tests/" in argv and "-n" not in argv]
    assert distributed, "no distributed `python -m pytest tests/` run in the CI workflow"


def test_pyproject_documents_no_serial_exemption() -> None:
    text = PYPROJECT.read_text(encoding="utf-8")
    assert "--deselect" not in text, "pyproject.toml still documents a --deselect recipe"


def test_the_lsp_lane_provisions_node_and_the_typescript_server_on_one_python() -> None:
    # NF-2026-00952: a lane that actually runs the TS/JS LSP enrichment tests.
    assert (REPO_ROOT / LSP_TEST_FILE).is_file(), f"missing {LSP_TEST_FILE}"
    body = _code(_lsp_lane())
    text = "\n".join(body)
    assert "runs-on: ubuntu-latest" in text
    assert "matrix" not in text, "the LSP lane runs one Python version, not a matrix"
    pythons = [line for line in body if line.strip().startswith("python-version:")]
    assert len(pythons) == 1, f"the LSP lane pins exactly one Python version: {pythons}"
    assert "uses: actions/setup-node@" in text
    installed: set[str] = set()
    for line in body:
        argv = shlex.split(line) if line.strip().startswith("npm ") else []
        if argv[1:2] in (["install"], ["i"]) and {"-g", "--global"} & set(argv):
            installed.update(part.split("@")[0] for part in argv[2:] if not part.startswith("-"))
    assert {"typescript-language-server", "typescript"} <= installed, (
        f"the LSP lane must npm-install the server and typescript globally: {sorted(installed)}"
    )


def test_the_lsp_lane_runs_the_whole_file_and_keeps_a_report_for_its_guard() -> None:
    runs = [
        argv for argv in map(shlex.split, _pytest_runs(_lsp_lane()))
        if LSP_TEST_FILE in argv
    ]
    assert len(runs) == 1, f"the LSP lane runs {LSP_TEST_FILE} exactly once: {runs}"
    (argv,) = runs
    # Only the arguments AFTER `python -m pytest`: its own `-m` is not a marker.
    arguments = set(argv[argv.index("pytest") + 1:])
    assert not {"--deselect", "-k", "-m"} & arguments, f"the lane runs the whole file: {argv}"
    assert "-rs" in argv, "skip reasons must reach the job log"
    reports = [part for part in argv if part.startswith("--junitxml=")]
    assert len(reports) == 1, f"the guard reads exactly one JUnit report: {argv}"


def _lsp_guard() -> tuple[str, str]:
    """(report argument, script) of the lane's ``python - <report> <<'PY'`` step."""
    lane = _lsp_lane()
    for start, line in enumerate(lane):
        opener = re.fullmatch(r"\s*python - (\S+) <<'PY'\s*", line)
        if opener is None:
            continue
        end = next((i for i in range(start + 1, len(lane)) if lane[i].strip() == "PY"), None)
        assert end is not None, "the LSP lane's skip guard heredoc is never closed"
        return opener.group(1), textwrap.dedent("\n".join(lane[start + 1:end])) + "\n"
    raise AssertionError("the LSP lane has no `python - <report> <<'PY'` skip guard step")


def _junit(*cases: tuple[str, str | None]) -> str:
    """A pytest-shaped JUnit report; each case is (name, skip message or None)."""
    body = "".join(
        f'<testcase classname="tests.test_lane" name="{name}">'
        + (f'<skipped type="pytest.skip" message="{why}">x.py:1: {why}</skipped>' if why else "")
        + "</testcase>"
        for name, why in cases
    )
    return (
        '<?xml version="1.0" encoding="utf-8"?>'
        f'<testsuites><testsuite name="pytest">{body}</testsuite></testsuites>'
    )


def test_the_lsp_lane_fails_when_any_test_skips_or_nothing_ran(
    tmp_path, monkeypatch, capsys,
) -> None:
    # The job fails on a skip because the guard step the workflow runs says so.
    # That script is read out of ci.yml and executed against JUnit reports, so
    # what is asserted is its behaviour, not the presence of its words.
    report_arg, script = _lsp_guard()
    (pytest_run,) = [
        argv for argv in map(shlex.split, _pytest_runs(_lsp_lane()))
        if LSP_TEST_FILE in argv
    ]
    assert f"--junitxml={report_arg}" in pytest_run, "the guard must read the report pytest writes"

    guard = tmp_path / "guard.py"
    guard.write_text(script, encoding="utf-8")
    report = tmp_path / "report.xml"
    monkeypatch.setattr(sys, "argv", [str(guard), str(report)])

    def run_guard() -> None:
        runpy.run_path(str(guard), run_name="__main__")

    report.write_text(_junit(("test_a", None), ("test_b", None)), encoding="utf-8")
    run_guard()
    assert "2 tests, none skipped" in capsys.readouterr().out

    report.write_text(_junit(("test_a", None), ("test_ts_js", "no server")), encoding="utf-8")
    with pytest.raises(SystemExit) as skipped:
        run_guard()
    assert "test_ts_js" in str(skipped.value.code) and "no server" in str(skipped.value.code)

    report.write_text(_junit(), encoding="utf-8")
    with pytest.raises(SystemExit, match="zero tests"):
        run_guard()

    report.unlink()
    with pytest.raises(OSError):
        run_guard()


def test_platform_qualification_manifests_stay_serial() -> None:
    # The measured win is the full suite and the local loop. The platform-owned
    # lock/process/temp manifests are fast serially and are the last place to
    # introduce a scheduling variable that cannot be reproduced off the runner.
    runs = _pytest_runs()
    assert runs, "no pytest invocation found in the CI workflow"
    qualification = [line for line in runs if "junitxml=qualification" in line]
    assert len(qualification) == 3, f"expected 3 qualification runs, found {len(qualification)}"
    for line in qualification:
        assert " -n 0 " in line, f"platform qualification must stay serial: {line}"
