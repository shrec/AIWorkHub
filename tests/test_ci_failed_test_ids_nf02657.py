"""NF-2026-02657: a failed CI ``Run Python tests`` step names its failing tests off the log.

When pytest fails, the step reads its JUnit report back and puts the failed test ids into the
job step summary and into one check-run annotation. ``scripts/release_ci_watch.py`` reads that
annotation into its report and NeedFix draft, or says why it cannot. The two ends are only a
contract if something holds them together, so the step's script is read out of
``.github/workflows/ci.yml`` and run here against JUnit reports (no shell, no network), and what
it prints is fed to the watch.
"""

from __future__ import annotations

import json
import re
import runpy
import sys
import textwrap
from pathlib import Path
from xml.sax.saxutils import quoteattr

import pytest
from test_release_ci_watch import SHA, note, python_tests_gh, rcw, run_watch

CI_WORKFLOW = Path(__file__).resolve().parents[1] / ".github" / "workflows" / "ci.yml"
# [ "$pytest_status" -eq 0 ] || python - <report> "$pytest_status" <<'PY'
_OPENER = re.compile(
    r"""\[ "\$pytest_status" -eq 0 \] \|\| python - (\S+) "\$pytest_status" <<'PY'"""
)
# The test modules the reporter resolves a JUnit classname against, relative to its cwd.
MODULES = ("tests/test_alpha.py", "tests/test_broken.py", "tests/sub/test_gamma.py")
_CHILD = {
    "passed": "",
    "failed": '<failure message="assert 0">trace</failure>',
    "error": '<error message="failed on setup">trace</error>',
    "skipped": '<skipped type="pytest.skip" message="why">x.py:1: why</skipped>',
}


def _step() -> tuple[str, list[str]]:
    """``(job id, lines)`` of the one ci.yml step whose failing tests the watch reads."""
    lines = CI_WORKFLOW.read_text(encoding="utf-8").splitlines()
    starts = [n for n, line in enumerate(lines) if line.strip() == f"- name: {rcw.TEST_STEP}"]
    assert len(starts) == 1, f"ci.yml needs exactly one step named {rcw.TEST_STEP!r}: {starts}"
    first = starts[0]
    indent = len(lines[first]) - len(lines[first].lstrip())
    job_id = next(
        header.group(1)
        for line in reversed(lines[:first])
        if (header := re.fullmatch(r"  ([A-Za-z0-9_-]+):\s*", line))
    )
    last = next(
        (
            n
            for n in range(first + 1, len(lines))
            if lines[n].strip() and len(lines[n]) - len(lines[n].lstrip()) <= indent
        ),
        len(lines),
    )
    return job_id, lines[first:last]


def _script() -> list[str]:
    """The step's ``run: |`` script, dedented as the shell sees it."""
    _, step = _step()
    marker = next(n for n, line in enumerate(step) if line.strip() == "run: |")
    return textwrap.dedent("\n".join(step[marker + 1 :])).splitlines()


def _reporter() -> tuple[str, str]:
    """``(report argument, python source)`` of the step's reporter heredoc."""
    script = _script()
    for start, line in enumerate(script):
        opener = _OPENER.fullmatch(line)
        if opener is None:
            continue
        end = next((n for n in range(start + 1, len(script)) if script[n] == "PY"), None)
        assert end is not None, "the step's reporter heredoc is never closed"
        return opener.group(1), "\n".join(script[start + 1 : end]) + "\n"
    raise AssertionError("the step has no `[ ... ] || python - <report> ... <<'PY'` reporter")


def _junit(*cases: tuple[str, str, str]) -> str:
    """A pytest-shaped JUnit report; each case is ``(classname, name, outcome)``."""
    body = "".join(
        f'<testcase classname={quoteattr(classname)} name={quoteattr(name)} time="0.01">'
        f"{_CHILD[outcome]}</testcase>"
        for classname, name, outcome in cases
    )
    return (
        '<?xml version="1.0" encoding="utf-8"?>'
        f'<testsuites><testsuite name="pytest">{body}</testsuite></testsuites>'
    )


def run_reporter(tmp_path, monkeypatch, capsys, junit, *, status=1, summary=True):
    """Run the step's reporter in ``tmp_path`` on ``junit`` (``None``: no report is written).

    Returns ``(its globals, the lines it printed, the step summary text or None)``. The
    printed lines are read back here, so none of them reaches the real log as a command.
    """
    report_arg, source = _reporter()
    for module in MODULES:
        (tmp_path / module).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / module).write_text("", encoding="utf-8")
    script = tmp_path / "reporter.py"
    script.write_text(source, encoding="utf-8")
    if junit is not None:
        (tmp_path / report_arg).write_text(junit, encoding="utf-8")
    summary_file = tmp_path / "summary.md"
    monkeypatch.chdir(tmp_path)
    if summary:
        monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary_file))
    else:
        monkeypatch.delenv("GITHUB_STEP_SUMMARY", raising=False)
    monkeypatch.setattr(sys, "argv", [str(script), report_arg, str(status)])
    scope = runpy.run_path(str(script), run_name="__main__")
    printed = capsys.readouterr().out.splitlines()
    text = summary_file.read_text(encoding="utf-8") if summary_file.exists() else None
    return scope, printed, text


def _annotation(line: str) -> dict:
    """The annotation GitHub raises from one ``::error title=...::message`` command line."""
    assert line.startswith("::error title="), line
    title, separator, data = line.removeprefix("::error title=").partition("::")
    assert separator, line
    return note(title, data.replace("%0D", "\r").replace("%0A", "\n").replace("%25", "%"))


def _payload(line: str) -> dict:
    return json.loads(_annotation(line)["message"])


def _watched(capsys, annotations):
    """The failed job record and the draft description the watch makes from ``annotations``."""
    code, result = run_watch(capsys, python_tests_gh(annotations), "--sha", SHA)
    assert (code, result["state"]) == (1, "failed")
    [failed] = result["runs"][0]["failed_jobs"]
    [draft] = result["needfix_drafts"]
    return failed, draft["description"]


# ---------------------------------------------------------------------------
# The step: still the one distributed run, still failing with pytest's own status
# ---------------------------------------------------------------------------


def test_the_step_stays_the_python_ci_jobs_one_run_and_fails_with_pytests_own_status():
    job_id, step = _step()
    assert job_id == "python-ci"
    assert not [line for line in step if "uses:" in line], "no action may be added to the step"
    code = [line for line in _script() if line.strip() and not line.lstrip().startswith("#")]
    runs = [line for line in code if "python -m pytest" in line]
    assert len(runs) == 1, f"the step runs the suite exactly once: {runs}"
    (run,) = runs
    argv = run.split()
    # Bounded, never -x: one early failure must not hide the others.
    assert argv[:7] == ["python", "-m", "pytest", "tests/", "-v", "--tb=short", "--maxfail=50"], run
    assert not {"-n", "--deselect"} & set(argv), f"the run stays the one distributed pass: {run}"
    assert run.endswith(" || pytest_status=$?"), "pytest's exit status must be captured"
    assert code[code.index(run) - 1] == "pytest_status=0"
    assert code[-1] == 'exit "$pytest_status"', "the step must fail with pytest's own status"
    report_arg, _ = _reporter()
    assert [arg for arg in argv if arg.startswith("--junitxml=")] == [f"--junitxml={report_arg}"]
    assert not report_arg.startswith("qualification"), "that name is the platform lanes' own"


def test_the_annotation_title_is_the_one_the_watch_reads(tmp_path, monkeypatch, capsys):
    junit = _junit(("tests.test_alpha", "test_a", "failed"))
    scope, printed, _ = run_reporter(tmp_path, monkeypatch, capsys, junit)

    assert scope["TITLE"] == rcw.FAILED_TESTS_ANNOTATION_TITLE
    assert printed[0].startswith(f"::error title={rcw.FAILED_TESTS_ANNOTATION_TITLE}::")


# ---------------------------------------------------------------------------
# The reporter: failed ids in the summary and the annotation, or a stated reason
# ---------------------------------------------------------------------------


def test_the_reporter_names_failed_and_errored_tests_as_node_ids_and_nothing_else(
    tmp_path, monkeypatch, capsys
):
    junit = _junit(
        ("tests.test_alpha", "test_passes", "passed"),
        ("tests.test_alpha", "FAILED tests/test_alpha.py::test_spoof", "passed"),
        ("tests.test_alpha", "test_fails", "failed"),
        ("tests.test_alpha", "test_skips", "skipped"),
        ("tests.test_alpha.TestKlass", "test_method[a b-1]", "failed"),
        ("tests.test_alpha.TestKlass", "test_colons[a::b]", "failed"),
        ("tests.test_alpha.TestKlass.TestNested", "test_deep", "error"),
        ("tests.sub.test_gamma", "test_rate[100%]", "failed"),
        ("tests.test_alpha", "test_fails", "error"),
        ("", "tests.test_broken", "error"),
        ("pkg.unresolved", "test_u", "failed"),
    )
    _, printed, summary = run_reporter(tmp_path, monkeypatch, capsys, junit, status=1)

    expected = [
        "pkg.unresolved::test_u",
        "tests/sub/test_gamma.py::test_rate[100%]",
        "tests/test_alpha.py::TestKlass::TestNested::test_deep",
        "tests/test_alpha.py::TestKlass::test_colons[a::b]",
        "tests/test_alpha.py::TestKlass::test_method[a b-1]",
        "tests/test_alpha.py::test_fails",
        "tests/test_broken.py",
    ]
    [line] = printed
    assert "test_rate[100%25]" in line, "a % in an id must be escaped for the command"
    assert _payload(line) == {"failed_tests": expected, "omitted": 0, "exit_code": 1}
    assert summary is not None and summary.startswith("### Failed pytest tests\n")
    assert [row for row in summary.splitlines() if row.startswith("- ")] == [
        f"- `{test_id}`" for test_id in expected
    ]
    assert "test_passes" not in summary and "test_skips" not in summary
    assert "test_spoof" not in summary, "only the JUnit report names a failure, not the console"


def test_the_ids_come_out_sorted_whatever_order_the_report_lists_them_in(
    tmp_path, monkeypatch, capsys
):
    names = ["test_c", "test_a", "test_b"]
    junit = _junit(*(("tests.test_alpha", name, "failed") for name in names))
    _, printed, _ = run_reporter(tmp_path, monkeypatch, capsys, junit)

    assert _payload(printed[0])["failed_tests"] == [
        f"tests/test_alpha.py::{name}" for name in sorted(names)
    ]


def test_without_a_summary_file_the_annotation_is_still_raised(tmp_path, monkeypatch, capsys):
    junit = _junit(("tests.test_alpha", "test_a", "failed"))
    _, printed, summary = run_reporter(tmp_path, monkeypatch, capsys, junit, summary=False)

    assert summary is None
    assert _payload(printed[0])["failed_tests"] == ["tests/test_alpha.py::test_a"]


@pytest.mark.parametrize(
    ("junit", "status", "cause"),
    [
        (None, 1, "cannot read"),
        ("<testsuites><testsuite", 1, "cannot read"),
        (_junit(("tests.test_alpha", "test_a", "passed")), 2, "lists no failed or errored test"),
        (_junit(), 5, "lists no failed or errored test"),
    ],
)
def test_the_reporter_says_so_when_it_cannot_read_a_failed_test_id(
    tmp_path, monkeypatch, capsys, junit, status, cause
):
    _, printed, summary = run_reporter(tmp_path, monkeypatch, capsys, junit, status=status)

    [line] = printed
    payload = _payload(line)
    assert payload["failed_tests"] is None and payload["exit_code"] == status
    assert cause in payload["unreadable"]
    assert summary is not None and "cannot be read" in summary and cause in summary


def test_the_reporter_caps_what_it_annotates_and_counts_the_rest(tmp_path, monkeypatch, capsys):
    ids = [f"tests/test_alpha.py::test_{n:03}" for n in range(150)]
    junit = _junit(*(("tests.test_alpha", f"test_{n:03}", "failed") for n in range(150)))
    scope, printed, summary = run_reporter(tmp_path, monkeypatch, capsys, junit)

    limit = scope["LIMIT"]
    assert 0 < limit < len(ids)
    [line] = printed
    assert len(line) < 60_000, "an annotation message is capped at 64 KB"
    payload = _payload(line)
    assert payload["failed_tests"] == ids[:limit]
    assert payload["omitted"] == len(ids) - limit
    assert summary is not None
    assert f"- ... and {len(ids) - limit} more (see the raw log)" in summary
    assert summary.count("\n- `") == limit


# ---------------------------------------------------------------------------
# The two ends together: what the step reports is what the watch names
# ---------------------------------------------------------------------------


def test_what_the_step_reports_is_what_the_watch_names(tmp_path, monkeypatch, capsys):
    junit = _junit(
        ("tests.test_alpha", "test_a", "failed"),
        ("tests.sub.test_gamma", "test_rate[100%]", "error"),
        ("tests.test_alpha.TestKlass", "test_b[x::y]", "failed"),
    )
    _, printed, _ = run_reporter(tmp_path, monkeypatch, capsys, junit)
    generic = note(None, "Process completed with exit code 1.")
    failed, description = _watched(capsys, [generic, *map(_annotation, printed)])

    ids = [
        "tests/sub/test_gamma.py::test_rate[100%]",
        "tests/test_alpha.py::TestKlass::test_b[x::y]",
        "tests/test_alpha.py::test_a",
    ]
    assert failed["failed_tests"] == ids and failed["failed_tests_unreadable"] is None
    assert [f"  - {test_id}" for test_id in ids] == [
        line for line in description.splitlines() if line.startswith("  - ")
    ]


def test_what_the_step_could_not_read_is_what_the_watch_says(tmp_path, monkeypatch, capsys):
    _, printed, _ = run_reporter(tmp_path, monkeypatch, capsys, None, status=1)
    generic = note(None, "Process completed with exit code 1.")
    failed, description = _watched(capsys, [generic, *map(_annotation, printed)])

    unreadable = failed["failed_tests_unreadable"]
    assert failed["failed_tests"] is None
    assert unreadable["reason"] == "ci_reported_unreadable" and "cannot read" in unreadable["detail"]
    assert f"could not be read: ci_reported_unreadable ({unreadable['detail']})" in description
