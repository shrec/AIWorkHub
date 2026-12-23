"""``scripts/release_ci_watch.py``: a release tag's CI and Release runs, watched."""

from __future__ import annotations

import importlib.util
import json
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "release_ci_watch.py"
_SPEC = importlib.util.spec_from_file_location("release_ci_watch", SCRIPT)
assert _SPEC is not None and _SPEC.loader is not None
rcw = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(rcw)

TAG = "v0.12.73"
SHA = "a" * 40


def gh_run(workflow, run_id, *, status="completed", conclusion="success", event="push"):
    return {
        "databaseId": run_id,
        "workflowName": workflow,
        "status": status,
        "conclusion": conclusion if status == "completed" else "",
        "event": event,
        "url": f"https://github.com/owner/repo/actions/runs/{run_id}",
    }


def job(name, conclusion, *steps, job_id=None):
    return {
        "name": name,
        "conclusion": conclusion,
        "steps": [{"name": step, "conclusion": outcome} for step, outcome in steps],
        **({} if job_id is None else {"databaseId": job_id}),
    }


class FakeGh:
    """Scripted ``gh``/``git`` replies; records every argv list it is handed.

    Each ``gh run list`` takes the next reply in ``polls``; the last one repeats.
    ``gh api`` annotation lookups are answered from ``annotations``, keyed by job id.
    """

    def __init__(self, polls, jobs=None, *, tag_commit=SHA, annotations=None):
        self.polls = list(polls)
        self.jobs = jobs or {}
        self.annotations = annotations or {}
        self.tag_commit = tag_commit
        self.calls = []

    def __call__(self, argv):
        assert isinstance(argv, list) and all(isinstance(arg, str) for arg in argv)
        self.calls.append(list(argv))
        if argv[:2] == ["git", "rev-parse"]:
            return subprocess.CompletedProcess(argv, 0, self.tag_commit + "\n", "")
        if argv[:3] == ["gh", "run", "list"]:
            reply = self.polls.pop(0) if len(self.polls) > 1 else self.polls[0]
            return subprocess.CompletedProcess(argv, 0, json.dumps(reply), "")
        if argv[:3] == ["gh", "run", "view"]:
            reply = {"jobs": self.jobs[int(argv[3])]}
            return subprocess.CompletedProcess(argv, 0, json.dumps(reply), "")
        if argv[:2] == ["gh", "api"]:
            reply = self.annotations[int(argv[-1].split("/")[-2])]
            return subprocess.CompletedProcess(argv, 0, json.dumps(reply), "")
        raise AssertionError(f"unexpected argv {argv}")

    def viewed(self):
        return [call[3] for call in self.calls if call[:3] == ["gh", "run", "view"]]

    def annotated(self):
        return [int(call[-1].split("/")[-2]) for call in self.calls if call[:2] == ["gh", "api"]]


class Ticker:
    """A monotonic clock that only moves when the watch sleeps."""

    def __init__(self):
        self.now = 0.0
        self.sleeps = []

    def clock(self):
        return self.now

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.now += seconds


def run_watch(capsys, runner, *args, ticker=None):
    ticker = ticker or Ticker()
    code = rcw.main(["--tag", TAG, *args], runner=runner, sleep=ticker.sleep, clock=ticker.clock)
    return code, json.loads(capsys.readouterr().out)


# ---------------------------------------------------------------------------
# Verdicts
# ---------------------------------------------------------------------------


def test_all_green_runs_exit_zero_with_no_drafts(capsys):
    gh = FakeGh(
        [
            [
                gh_run("CI", 11),
                gh_run("Release", 12),
                gh_run("CI", 13, conclusion="failure", event="pull_request"),
                gh_run("Docs", 14, conclusion="failure"),
            ]
        ]
    )
    code, result = run_watch(capsys, gh, "--sha", SHA)

    assert (code, result["state"]) == (0, "green")
    assert (result["tag"], result["sha"]) == (TAG, SHA)
    assert [(run["workflow"], run["id"], run["conclusion"]) for run in result["runs"]] == [
        ("CI", 11, "success"),
        ("Release", 12, "success"),
    ]
    assert result["needfix_drafts"] == [] and result["pending"] == []
    assert gh.calls == [
        [
            "gh", "run", "list", "--commit", SHA, "--limit", str(rcw.RUN_LIST_LIMIT),
            "--json", "databaseId,workflowName,status,conclusion,event,url",
        ]
    ]


def test_a_failed_ci_run_is_drafted_with_its_failing_job_and_step_names(capsys):
    failed_ci = gh_run("CI", 21, conclusion="failure")
    gh = FakeGh(
        [
            [failed_ci, gh_run("Release", 22, status="in_progress")],
            [failed_ci, gh_run("Release", 22, conclusion="success")],
        ],
        {
            21: [
                job(
                    "test (ubuntu-latest, 3.14)",
                    "failure",
                    ("Set up job", "success"),
                    ("Run pytest", "failure"),
                    ("Upload report", "skipped"),
                ),
                job("test (ubuntu-latest, 3.12)", "success", ("Run pytest", "success")),
                job("package", "skipped"),
            ]
        },
    )
    ticker = Ticker()
    code, result = run_watch(capsys, gh, "--sha", SHA, ticker=ticker)

    assert (code, result["state"]) == (1, "failed")
    assert ticker.sleeps == [30.0]
    assert gh.viewed() == ["21"]
    failing = [{"name": "test (ubuntu-latest, 3.14)", "failed_steps": ["Run pytest"]}]
    assert result["runs"][0]["failed_jobs"] == failing
    assert result["runs"][1]["failed_jobs"] == []
    [draft] = result["needfix_drafts"]
    assert draft["title"] == "Release v0.12.73: CI run 21 concluded failure"
    assert (draft["kind"], draft["severity"]) == ("bug", "high")
    assert draft["tags"] == ["release", "ci", "v0.12.73"]
    assert draft["evidence"] == {
        "tag": TAG,
        "sha": SHA,
        "workflow": "CI",
        "run_id": 21,
        "run_url": "https://github.com/owner/repo/actions/runs/21",
        "conclusion": "failure",
        "failed_jobs": failing,
    }
    assert "- test (ubuntu-latest, 3.14): Run pytest" in draft["description"]


def test_runs_still_running_past_the_timeout_exit_two_without_drafts(capsys):
    gh = FakeGh([[gh_run("CI", 31, status="in_progress")]])
    ticker = Ticker()
    code, result = run_watch(
        capsys, gh, "--sha", SHA, "--timeout-seconds", "90", "--poll-seconds", "30", ticker=ticker
    )

    assert (code, result["state"]) == (2, "timeout")
    assert result["needfix_drafts"] == []
    assert result["pending"] == [
        {"workflow": "CI", "id": 31, "status": "in_progress"},
        {"workflow": "Release", "id": None, "status": "not_registered"},
    ]
    assert ticker.sleeps == [30.0, 30.0, 30.0]
    assert [call[:3] for call in gh.calls] == [["gh", "run", "list"]] * 4


def test_a_poll_interval_longer_than_the_timeout_waits_only_until_the_deadline(capsys):
    gh = FakeGh(
        [
            [gh_run("CI", 33, status="in_progress"), gh_run("Release", 34)],
            [gh_run("CI", 33), gh_run("Release", 34)],
        ]
    )
    ticker = Ticker()
    code = rcw.main(
        ["--tag", TAG, "--sha", SHA, "--timeout-seconds", "10", "--poll-seconds", "30"],
        runner=gh,
        sleep=ticker.sleep,
        clock=ticker.clock,
    )
    captured = capsys.readouterr()

    assert (code, json.loads(captured.out)["state"]) == (0, "green")
    assert ticker.sleeps == [10.0]
    assert "next check in 10s" in captured.err
    assert [call[:3] for call in gh.calls] == [["gh", "run", "list"]] * 2


def test_a_failed_run_exits_one_even_with_another_pending_at_the_timeout(capsys):
    gh = FakeGh(
        [[gh_run("CI", 35, conclusion="failure"), gh_run("Release", 36, status="queued")]],
        {35: [job("test (ubuntu-latest, 3.14)", "failure", ("Run pytest", "failure"))]},
    )
    ticker = Ticker()
    code, result = run_watch(
        capsys, gh, "--sha", SHA, "--timeout-seconds", "60", "--poll-seconds", "30", ticker=ticker
    )

    assert (code, result["state"]) == (1, "failed")
    assert result["pending"] == [{"workflow": "Release", "id": 36, "status": "queued"}]
    [draft] = result["needfix_drafts"]
    assert draft["title"] == "Release v0.12.73: CI run 35 concluded failure"
    assert draft["evidence"]["failed_jobs"] == [
        {"name": "test (ubuntu-latest, 3.14)", "failed_steps": ["Run pytest"]}
    ]
    assert ticker.sleeps == [30.0, 30.0]


def test_every_failed_run_gets_a_draft_and_repo_and_output_are_honoured(tmp_path, capsys):
    gh = FakeGh(
        [[gh_run("Release", 42, conclusion="cancelled"), gh_run("CI", 41, conclusion="failure")]],
        {41: [job("lint", "failure", ("ruff", "failure"))], 42: []},
    )
    output = tmp_path / "drafts.json"
    code, result = run_watch(
        capsys, gh, "--sha", SHA, "--repo", "owner/repo", "--output", str(output)
    )

    assert (code, result["state"]) == (1, "failed")
    assert [draft["title"] for draft in result["needfix_drafts"]] == [
        "Release v0.12.73: CI run 41 concluded failure",
        "Release v0.12.73: Release run 42 concluded cancelled",
    ]
    assert result["needfix_drafts"][1]["evidence"]["failed_jobs"] == []
    assert gh.viewed() == ["41", "42"]
    assert all(call[-2:] == ["--repo", "owner/repo"] for call in gh.calls)
    assert json.loads(output.read_text(encoding="utf-8")) == result


def test_without_sha_the_tag_commit_comes_from_git_rev_parse(capsys):
    commit = "b" * 40
    gh = FakeGh([[gh_run("CI", 51), gh_run("Release", 52)]], tag_commit=commit)
    code, result = run_watch(capsys, gh)

    assert (code, result["sha"]) == (0, commit)
    assert gh.calls[0] == ["git", "rev-parse", "--verify", "v0.12.73^{commit}"]
    assert gh.calls[1][:5] == ["gh", "run", "list", "--commit", commit]


# ---------------------------------------------------------------------------
# Errors: exit 2 with a named reason; only a run already seen failing is drafted
# ---------------------------------------------------------------------------


def _replying(rc, stdout="", stderr=""):
    return lambda argv: subprocess.CompletedProcess(argv, rc, stdout, stderr)


def _missing(argv):
    raise FileNotFoundError(2, "No such file or directory", argv[0])


def _hanging(argv):
    raise subprocess.TimeoutExpired(argv, rcw.COMMAND_TIMEOUT_SECONDS)


_TOO_MANY_RUNS = json.dumps([gh_run("Other", n) for n in range(rcw.RUN_LIST_LIMIT)])


@pytest.mark.parametrize(
    ("runner", "reason"),
    [
        (_replying(4, stderr="run gh auth login"), "gh_failed"),
        (_replying(0, stdout="not json"), "gh_bad_output"),
        (_replying(0, stdout=json.dumps({"runs": []})), "gh_bad_output"),
        (_replying(0, stdout=_TOO_MANY_RUNS), "gh_run_list_truncated"),
        (_missing, "gh_unavailable"),
        (_hanging, "gh_timeout"),
    ],
)
def test_a_gh_problem_exits_two_with_a_named_reason_and_no_drafts(capsys, runner, reason):
    code, result = run_watch(capsys, runner, "--sha", SHA)
    assert (code, result["state"], result["reason"]) == (2, "error", reason)
    assert result["needfix_drafts"] == []


def test_an_unknown_tag_or_a_short_sha_exits_two_before_gh_runs(capsys):
    code, result = run_watch(capsys, _replying(128, stderr="fatal: Needed a single revision"))
    assert (code, result["state"], result["reason"]) == (2, "error", "tag_not_found")
    gh = FakeGh([[]])
    code, result = run_watch(capsys, gh, "--sha", "abc1234")
    assert (code, result["reason"]) == (2, "invalid_sha")
    assert gh.calls == []


def test_a_gh_error_after_a_run_failed_exits_two_and_still_drafts_that_run(capsys):
    failed_ci = gh_run("CI", 61, conclusion="failure")
    gh = FakeGh([[failed_ci, gh_run("Release", 62, status="in_progress")]])
    polls = 0

    def runner(argv):
        nonlocal polls
        if argv[:3] == ["gh", "run", "list"]:
            polls += 1
            if polls > 1:
                return subprocess.CompletedProcess(argv, 1, "", "HTTP 502: Bad Gateway")
        return gh(argv)

    code, result = run_watch(capsys, runner, "--sha", SHA)

    assert (code, result["state"], result["reason"]) == (2, "error", "gh_failed")
    assert polls == 2
    [draft] = result["needfix_drafts"]
    assert draft["title"] == "Release v0.12.73: CI run 61 concluded failure"
    assert draft["evidence"]["failed_jobs"] == []
    assert gh.viewed() == []


def test_an_unwritable_output_exits_two_after_printing_the_verdict(tmp_path, capsys):
    gh = FakeGh([[gh_run("CI", 71), gh_run("Release", 72)]])
    ticker = Ticker()
    code = rcw.main(
        ["--tag", TAG, "--sha", SHA, "--output", str(tmp_path)],
        runner=gh,
        sleep=ticker.sleep,
        clock=ticker.clock,
    )
    captured = capsys.readouterr()

    assert code == 2
    assert json.loads(captured.out)["state"] == "green"
    assert f"cannot write {tmp_path}" in captured.err
    assert tmp_path.is_dir()


@pytest.mark.parametrize(
    "args",
    [
        ["--tag=-x"],
        ["--tag", "v1 x"],
        ["--tag", TAG, "--repo", "not a repo"],
        ["--tag", TAG, "--timeout-seconds", "-1"],
        ["--tag", TAG, "--timeout-seconds", "inf"],
        ["--tag", TAG, "--poll-seconds", "0"],
    ],
)
def test_bad_arguments_exit_two_before_any_command_runs(args):
    gh = FakeGh([[]])
    with pytest.raises(SystemExit) as caught:
        rcw.main(args, runner=gh)
    assert caught.value.code == 2
    assert gh.calls == []


def test_main_needs_no_module_docstring(monkeypatch, capsys):
    # ``python -OO`` strips docstrings, so the parser description must not index into one.
    monkeypatch.setattr(rcw, "__doc__", None)
    gh = FakeGh([[gh_run("CI", 81), gh_run("Release", 82)]])
    code, result = run_watch(capsys, gh, "--sha", SHA)

    assert (code, result["state"]) == (0, "green")


# ---------------------------------------------------------------------------
# argv lists, never a shell
# ---------------------------------------------------------------------------


def test_the_default_runner_runs_an_argv_list_without_a_shell(monkeypatch):
    seen = {}

    def fake_run(argv, **kwargs):
        seen.update(kwargs, argv=argv)
        return subprocess.CompletedProcess(argv, 0, "[]", "")

    monkeypatch.setattr(rcw.subprocess, "run", fake_run)
    assert rcw.run_argv(["gh", "run", "list"]).stdout == "[]"
    assert seen["argv"] == ["gh", "run", "list"]
    assert "shell" not in seen
    assert seen["timeout"] == rcw.COMMAND_TIMEOUT_SECONDS
    assert "shell=True" not in SCRIPT.read_text(encoding="utf-8")


# ---------------------------------------------------------------------------
# NF-2026-02657: a failed "Run Python tests" step names its failing tests
# ---------------------------------------------------------------------------

TESTS_TITLE = rcw.FAILED_TESTS_ANNOTATION_TITLE
FAILING_IDS = ["tests/test_a.py::test_x", "tests/test_b.py::TestC::test_y[p q]"]
ANNOTATIONS_501 = "check-runs/501/annotations?per_page=100"


def note(title, message):
    """One check-run annotation, shaped as ``gh api .../annotations`` returns it."""
    return {
        "path": ".github",
        "start_line": 1,
        "end_line": 1,
        "annotation_level": "failure",
        "title": title,
        "message": message,
    }


def ids_note(*ids, omitted=0):
    """The annotation the CI step raises for ``ids``: its message is the JSON the watch reads."""
    report = {"failed_tests": list(ids), "omitted": omitted, "exit_code": 1}
    return note(TESTS_TITLE, json.dumps(report))


def python_tests_gh(annotations, *, job_id=501):
    """A failed CI run whose Python job failed the test step, and a green Release run."""
    return FakeGh(
        [[gh_run("CI", 91, conclusion="failure"), gh_run("Release", 92)]],
        {
            91: [
                job(
                    "Python (3.14)",
                    "failure",
                    ("Set up job", "success"),
                    (rcw.TEST_STEP, "failure"),
                    job_id=job_id,
                ),
                job("Python (3.12)", "success", (rcw.TEST_STEP, "success"), job_id=502),
            ]
        },
        annotations={501: annotations},
    )


def _api_replying(gh, reply):
    """``gh`` for everything but the annotations call, which gets ``reply``."""
    return lambda argv: reply(argv) if argv[:2] == ["gh", "api"] else gh(argv)


def test_a_failed_python_tests_step_names_its_failing_tests_in_the_report_and_the_draft(capsys):
    gh = python_tests_gh(
        [note(None, "Process completed with exit code 1."), ids_note(*FAILING_IDS)]
    )
    code, result = run_watch(capsys, gh, "--sha", SHA)

    assert (code, result["state"]) == (1, "failed")
    failing = {
        "name": "Python (3.14)",
        "failed_steps": ["Run Python tests"],
        "failed_tests": FAILING_IDS,
        "failed_tests_omitted": 0,
        "failed_tests_unreadable": None,
    }
    assert result["runs"][0]["failed_jobs"] == [failing]
    [draft] = result["needfix_drafts"]
    assert draft["evidence"]["failed_jobs"] == [failing]
    assert draft["description"].endswith(
        "\n".join(
            [
                "- Python (3.14): Run Python tests",
                "  failing tests (2):",
                "  - tests/test_a.py::test_x",
                "  - tests/test_b.py::TestC::test_y[p q]",
            ]
        )
    )
    assert gh.annotated() == [501]
    assert gh.calls[-1] == ["gh", "api", f"repos/{{owner}}/{{repo}}/{ANNOTATIONS_501}"]


@pytest.mark.parametrize(
    ("repo", "api"),
    [
        (None, ["gh", "api", "repos/{owner}/{repo}/" + ANNOTATIONS_501]),
        ("owner/repo", ["gh", "api", "repos/owner/repo/" + ANNOTATIONS_501]),
        (
            "ghe.example.com/owner/repo",
            ["gh", "api", "--hostname", "ghe.example.com", "repos/owner/repo/" + ANNOTATIONS_501],
        ),
    ],
)
def test_the_annotation_lookup_puts_the_repo_in_the_api_path_not_in_a_repo_flag(capsys, repo, api):
    gh = python_tests_gh([ids_note(*FAILING_IDS)])
    run_watch(capsys, gh, "--sha", SHA, *(["--repo", repo] if repo else []))

    assert [call for call in gh.calls if call[:2] == ["gh", "api"]] == [api]


@pytest.mark.parametrize(
    ("reason", "annotations", "job_id"),
    [
        ("no_test_annotation", [note(None, "Process completed with exit code 1.")], 501),
        ("no_test_annotation", [], 501),
        ("ambiguous_test_annotation", [ids_note("a.py::t"), ids_note("b.py::t")], 501),
        ("bad_test_annotation", [note(TESTS_TITLE, "not json")], 501),
        ("bad_test_annotation", [note(TESTS_TITLE, None)], 501),
        ("bad_test_annotation", [note(TESTS_TITLE, json.dumps(["a.py::t"]))], 501),
        ("bad_test_annotation", [note(TESTS_TITLE, json.dumps({"failed_tests": []}))], 501),
        ("bad_test_annotation", [note(TESTS_TITLE, json.dumps({"failed_tests": [""]}))], 501),
        (
            "bad_test_annotation",
            [note(TESTS_TITLE, json.dumps({"failed_tests": ["a.py::t"], "omitted": -1}))],
            501,
        ),
        (
            "bad_test_annotation",
            [note(TESTS_TITLE, json.dumps({"failed_tests": ["a.py::t"]}))],
            501,
        ),
        ("job_id_missing", [ids_note("a.py::t")], None),
    ],
)
def test_ids_that_cannot_be_read_are_reported_with_a_reason_not_dropped(
    capsys, reason, annotations, job_id
):
    gh = python_tests_gh(annotations, job_id=job_id)
    code, result = run_watch(capsys, gh, "--sha", SHA)

    assert (code, result["state"]) == (1, "failed")
    [failed] = result["runs"][0]["failed_jobs"]
    assert failed["failed_steps"] == ["Run Python tests"]
    assert failed["failed_tests"] is None and failed["failed_tests_omitted"] == 0
    assert failed["failed_tests_unreadable"]["reason"] == reason
    [draft] = result["needfix_drafts"]
    lines = draft["description"].splitlines()
    assert "- Python (3.14): Run Python tests" in lines
    [unread] = [line for line in lines if "could not be read" in line]
    assert f"failing test ids could not be read: {reason}" in unread
    assert draft["evidence"]["failed_jobs"] == [failed]
    assert gh.annotated() == ([] if job_id is None else [501])


@pytest.mark.parametrize(
    ("reply", "reason", "shown"),
    [
        (_replying(1, stderr="HTTP 403: Resource not accessible"), "gh_failed", "HTTP 403"),
        (_replying(0, stdout="not json"), "gh_bad_output", "check-runs/501/annotations"),
        (_replying(0, stdout=json.dumps({"message": "Not Found"})), "gh_bad_output", "Not Found"),
        (_missing, "gh_unavailable", "check-runs/501/annotations"),
        (_hanging, "gh_timeout", "check-runs/501/annotations"),
    ],
)
def test_a_failed_annotation_lookup_is_reported_for_its_job_and_is_not_fatal(
    capsys, reply, reason, shown
):
    gh = python_tests_gh([])
    code, result = run_watch(capsys, _api_replying(gh, reply), "--sha", SHA)

    assert (code, result["state"]) == (1, "failed")
    assert result["runs"][1]["failed_jobs"] == []
    [failed] = result["runs"][0]["failed_jobs"]
    assert failed["failed_tests"] is None
    assert failed["failed_tests_unreadable"]["reason"] == reason
    [draft] = result["needfix_drafts"]
    assert f"failing test ids could not be read: {reason} (" in draft["description"]
    assert shown in draft["description"]


def test_the_reason_the_ci_step_itself_gave_reaches_the_draft(capsys):
    cause = "cannot read python-tests.xml: gone"
    report = {"failed_tests": None, "unreadable": cause, "exit_code": 2}
    gh = python_tests_gh([note(TESTS_TITLE, json.dumps(report))])
    _, result = run_watch(capsys, gh, "--sha", SHA)

    [failed] = result["runs"][0]["failed_jobs"]
    assert failed["failed_tests_unreadable"] == {"reason": "ci_reported_unreadable", "detail": cause}
    [draft] = result["needfix_drafts"]
    assert f"failing test ids could not be read: ci_reported_unreadable ({cause})" in (
        draft["description"]
    )


def test_ids_past_the_ci_steps_cap_are_counted_in_the_draft(capsys):
    gh = python_tests_gh([ids_note(*FAILING_IDS, omitted=7)])
    _, result = run_watch(capsys, gh, "--sha", SHA)

    [failed] = result["runs"][0]["failed_jobs"]
    assert (failed["failed_tests"], failed["failed_tests_omitted"]) == (FAILING_IDS, 7)
    [draft] = result["needfix_drafts"]
    assert "  failing tests (9):" in draft["description"]
    assert "  - ... and 7 more (see the run's raw log)" in draft["description"].splitlines()


def test_a_job_that_failed_before_the_test_step_is_not_asked_for_test_ids(capsys):
    gh = FakeGh(
        [[gh_run("CI", 93, conclusion="failure"), gh_run("Release", 94)]],
        {
            93: [
                job(
                    "Python (3.14)",
                    "failure",
                    ("Install package", "failure"),
                    (rcw.TEST_STEP, "skipped"),
                    job_id=601,
                )
            ]
        },
    )
    code, result = run_watch(capsys, gh, "--sha", SHA)

    assert (code, result["state"]) == (1, "failed")
    assert result["runs"][0]["failed_jobs"] == [
        {"name": "Python (3.14)", "failed_steps": ["Install package"]}
    ]
    assert gh.annotated() == []


def test_the_api_helper_refuses_a_malformed_repo_before_running_anything():
    gh = FakeGh([[]])
    for repo in ("not a repo", "owner/.", "owner/..", "host.test/owner/.."):
        with pytest.raises(rcw.WatchError) as caught:
            rcw.gh_api_json(gh, repo, "check-runs/1/annotations")
        assert caught.value.reason == "invalid_repo"
    assert gh.calls == []
