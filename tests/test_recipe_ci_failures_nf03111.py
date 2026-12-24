"""NF-2026-03111: ``aiworkhub.operator.ci_failures`` answers about the PUSHED commit.

gh is always a stub here (``subprocess.run`` is replaced for argv[0] == "gh";
git runs for real), so nothing touches the network.
"""

from __future__ import annotations

import importlib
import json
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest

from aiworkhub import ci_status
from aiworkhub import manager_operator_recipes as leaf
from aiworkhub import manager_recipe_tools as mrt
from aiworkhub import tool_recipes as tr
from aiworkhub.recipes import ci_failures as cf

REAL_RUN = subprocess.run
SHA = "a" * 40
RUN_URL = "https://github.com/o/r/actions/runs/12345"
JOB_URL = RUN_URL + "/job/777"

# The parameters of aiworkhub_needfix_add a draft may carry (server.py).
NEEDFIX_ADD_ARGUMENTS = {
    "title",
    "description",
    "scope",
    "provenance",
    "evidence",
    "status",
    "kind",
    "severity",
    "tags",
    "scope_files",
    "scope_symbols",
    "evidence_refs",
    "readiness_score",
    "caused_by",
}

LOG = "\n".join(
    [
        "Windows test\tRun tests\t2026-03-01T10:00:00.1000000Z collecting 3 items",
        "Windows test\tRun tests\t2026-03-01T10:00:01.1000000Z "
        "\x1b[31mFAILED\x1b[0m tests/test_a.py::test_x - assert 1 == 2",
        "Windows test\tRun tests\t2026-03-01T10:00:02.1000000Z E       assert 1 == 2",
        "Windows test\tRun tests\t2026-03-01T10:00:03.1000000Z "
        "##[error]Process completed with exit code 1.",
        "Windows test\tPost Run actions/checkout@v4\t2026-03-01T10:00:04.1000000Z Post job cleanup.",
        "Windows test\tComplete job\t2026-03-01T10:00:05.1000000Z Cleaning up orphan processes",
    ]
)


def _row(workflow: str, status: str, conclusion: str, run_id: int | str) -> dict[str, str]:
    return {
        "workflowName": workflow,
        "name": workflow,
        "status": status,
        "conclusion": conclusion,
        "url": f"https://github.com/o/r/actions/runs/{run_id}",
        "createdAt": "2026-03-01T10:00:00Z",
        "headSha": SHA,
    }


def _job(job_id: int, name: str, conclusion: str, steps: list[tuple[str, str]]) -> dict[str, Any]:
    return {
        "databaseId": job_id,
        "name": name,
        "conclusion": conclusion,
        "url": f"{RUN_URL}/job/{job_id}",
        "steps": [{"name": n, "conclusion": c} for n, c in steps],
    }


class FakeGh:
    """Stands in for ``subprocess.run`` when argv[0] is gh; git stays real."""

    def __init__(self, rows, jobs=None, log=LOG, list_error=None, view_error=None):
        self.rows = rows
        self.jobs = jobs if jobs is not None else []
        self.log = log
        self.list_error = list_error
        self.view_error = view_error
        self.calls: list[list[str]] = []
        self.kwargs: list[dict[str, Any]] = []

    def __call__(self, argv, **kwargs):
        if argv[0] != "gh":
            return REAL_RUN(argv, **kwargs)
        self.calls.append(list(argv))
        self.kwargs.append(kwargs)
        failure = self.list_error if argv[2] == "list" else self.view_error
        if isinstance(failure, BaseException):
            raise failure
        if failure:
            return subprocess.CompletedProcess(argv, 1, "", failure)
        if argv[2] == "list":
            out = json.dumps(self.rows)
        elif "--log-failed" in argv:
            out = self.log
        else:
            out = json.dumps({"jobs": self.jobs})
        return subprocess.CompletedProcess(argv, 0, out, "")


@pytest.fixture
def repo(tmp_path, monkeypatch):
    root = tmp_path / "repo"
    (root / ".aiworkhub").mkdir(parents=True)
    monkeypatch.chdir(root)
    ci_status.clear_cache()
    return root


def _run(capsys, *argv: str, refused: bool = False) -> tuple[int, dict[str, Any]]:
    code = cf.main(list(argv))
    out = json.loads(capsys.readouterr().out)
    # An answered question exits 0; show the payload when it did not.
    assert (code == 2) is refused, (code, out)
    return code, out


def _install(monkeypatch, fake: FakeGh) -> FakeGh:
    """Route every gh call to ``fake``.

    tests/conftest.py replaces ``ci_status._run_gh`` with a "gh not found"
    stub for the whole suite, so the run-list call is routed to the fake
    here, with the same argv and keyword arguments ``ci_status`` uses.
    """

    def run_list(repo_root, sha):
        argv = ["gh", "run", "list", "--commit", sha, "--limit", "50", "--json", "x"]
        try:
            proc = fake(
                argv,
                capture_output=True,
                encoding="utf-8",
                errors="replace",
                timeout=10,
                check=False,
                cwd=str(repo_root),
            )
        except FileNotFoundError:
            return -1, "", "gh_not_found"
        return proc.returncode, proc.stdout or "", proc.stderr or ""

    monkeypatch.setattr(subprocess, "run", fake)
    monkeypatch.setattr(ci_status, "_run_gh", run_list)
    return fake


def test_red_windows_job_names_the_step_and_cuts_the_cleanup(repo, monkeypatch, capsys):
    fake = _install(
        monkeypatch,
        FakeGh(
            [_row("CI", "completed", "failure", 12345), _row("Docs", "completed", "success", 222)],
            jobs=[
                _job(776, "Linux test", "success", [("Run tests", "success")]),
                _job(
                    777,
                    "Windows test",
                    "failure",
                    [("Set up job", "success"), ("Run tests", "failure"), ("Post", "skipped")],
                ),
            ],
        ),
    )

    code, out = _run(capsys, "--ref", SHA)

    assert code == 0 and out["ok"] is True
    assert out["schema_id"] == "aiworkhub.recipe.ci_failures.v1"
    assert (out["state"], out["sha"], out["ref"]) == ("red", SHA, SHA)
    assert [r["workflow"] for r in out["runs"]] == ["CI", "Docs"]
    assert out["omitted_failures"] == 0
    (failure,) = out["failures"]
    assert (failure["workflow"], failure["job"], failure["step"]) == (
        "CI",
        "Windows test",
        "Run tests",
    )
    assert failure["url"] == JOB_URL
    excerpt = failure["excerpt"]
    assert "FAILED tests/test_a.py::test_x - assert 1 == 2" in excerpt
    assert "E       assert 1 == 2" in excerpt
    assert excerpt.splitlines()[-1] == "##[error]Process completed with exit code 1."
    for noise in ("Post job cleanup", "Cleaning up orphan", "\x1b", "\t", "2026-03-01"):
        assert noise not in excerpt
    (draft,) = out["needfix_drafts"]
    assert set(draft) <= NEEDFIX_ADD_ARGUMENTS
    assert {"title", "description"} <= set(draft)
    assert draft["title"] == "CI red: CI / Windows test / Run tests"
    assert (draft["kind"], draft["severity"], draft["scope"]) == ("bug", "high", "ci")
    assert SHA in draft["description"] and JOB_URL in draft["description"]
    assert "assert 1 == 2" in draft["description"]
    # Argv lists, utf-8, the repository root: nothing composed into a string.
    detail = [c for c in fake.calls if c[2] == "view"]
    assert detail == [
        ["gh", "run", "view", "12345", "--json", "jobs"],
        ["gh", "run", "view", "12345", "--job", "777", "--log-failed"],
    ]
    for call, kwargs in zip(fake.calls, fake.kwargs):
        assert Path(kwargs["cwd"]).resolve() == repo.resolve()
        assert kwargs["encoding"] == "utf-8" and kwargs["errors"] == "replace"
        assert kwargs["timeout"] <= 60
        assert kwargs.get("shell", False) is False


def test_default_ref_is_the_upstream_commit_not_head(tmp_path, monkeypatch, capsys):
    if shutil.which("git") is None:
        pytest.skip("git is not installed")
    bare = tmp_path / "origin.git"
    work = tmp_path / "work"
    (work / ".aiworkhub").mkdir(parents=True)

    def git(cwd: Path, *args: str) -> str:
        proc = REAL_RUN(
            [
                "git",
                "-c",
                "user.name=t",
                "-c",
                "user.email=t@example.invalid",
                "-c",
                "commit.gpgsign=false",
                *args,
            ],
            cwd=str(cwd),
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            check=True,
        )
        return proc.stdout.strip()

    # No local transport (clone/push/fetch): the worker validation sandbox denies it
    # (NF-2026-01116), as tests/support/retention.py:repository() records. The pushed
    # commit is marked with update-ref, which is all ``@{upstream}`` reads.
    git(work, "init")
    git(work, "symbolic-ref", "HEAD", "refs/heads/main")
    git(work, "remote", "add", "origin", str(bare))
    git(work, "commit", "--allow-empty", "-m", "pushed")
    pushed = git(work, "rev-parse", "HEAD")
    git(work, "update-ref", "refs/remotes/origin/main", pushed)
    git(work, "branch", "--set-upstream-to=origin/main", "main")
    git(work, "commit", "--allow-empty", "-m", "local only")
    head = git(work, "rev-parse", "HEAD")
    assert pushed != head

    queried: list[str] = []

    def fake_list(repo_root, sha):
        queried.append(sha)
        return 0, "[]", ""

    monkeypatch.chdir(work)
    ci_status.clear_cache()
    monkeypatch.setattr(ci_status, "_run_gh", fake_list)

    code, out = _run(capsys)

    assert code == 0
    assert queried == [pushed]
    assert out["sha"] == pushed and out["ref"] == "@{upstream}"
    assert out["state"] == "no_runs"
    # The recipe's own default, 'none', is the same thing.
    queried.clear()
    code, out = _run(capsys, "--ref", "none")
    assert (code, queried, out["ref"]) == (0, [pushed], "@{upstream}")


def test_branch_without_upstream_keeps_the_no_commit_sha_reason(tmp_path, monkeypatch, capsys):
    if shutil.which("git") is None:
        pytest.skip("git is not installed")
    work = tmp_path / "solo"
    (work / ".aiworkhub").mkdir(parents=True)
    REAL_RUN(["git", "init"], cwd=str(work), capture_output=True, check=True)
    monkeypatch.chdir(work)
    ci_status.clear_cache()
    fake = _install(monkeypatch, FakeGh([]))

    code, out = _run(capsys, refused=True)

    assert code == 2 and out["ok"] is False
    assert out["reason"] == "no_commit_sha"
    assert fake.calls == []


@pytest.mark.parametrize(
    ("rows", "state"),
    [
        ([_row("CI", "completed", "success", 1), _row("Docs", "completed", "skipped", 2)], "green"),
        ([_row("CI", "completed", "success", 1), _row("Docs", "in_progress", "", 2)], "pending"),
        ([_row("CI", "queued", "", 1)], "pending"),
        ([], "no_runs"),
    ],
)
def test_green_pending_and_no_runs_are_answers_with_exit_zero(
    repo, monkeypatch, capsys, rows, state
):
    fake = _install(monkeypatch, FakeGh(rows))

    code, out = _run(capsys, "--ref", SHA)

    assert code == 0 and out["ok"] is True
    assert out["state"] == state
    assert out["failures"] == [] and out["needfix_drafts"] == []
    assert out["omitted_failures"] == 0
    assert [c[2] for c in fake.calls] == ["list"]  # no detail call without a red run


def test_gh_missing_is_exit_two_with_a_reason(repo, monkeypatch, capsys):
    _install(monkeypatch, FakeGh([], list_error=FileNotFoundError("gh")))

    code, out = _run(capsys, "--ref", SHA, refused=True)

    assert code == 2 and out["ok"] is False
    assert out["reason"] == "gh_not_found"


def test_gh_unauthenticated_is_exit_two_with_a_reason(repo, monkeypatch, capsys):
    _install(
        monkeypatch,
        FakeGh([], list_error="To get started with GitHub CLI, please run:  gh auth login"),
    )

    code, out = _run(capsys, "--ref", SHA, refused=True)

    assert code == 2 and out["ok"] is False
    assert out["reason"] == "gh_unauthenticated"


def test_a_failing_detail_call_keeps_the_red_run_in_the_reply(repo, monkeypatch, capsys):
    _install(
        monkeypatch,
        FakeGh([_row("CI", "completed", "failure", 12345)], view_error="HTTP 502 bad gateway"),
    )

    code, out = _run(capsys, "--ref", SHA)

    assert code == 0 and out["ok"] is True
    assert out["state"] == "red"
    (run,) = out["runs"]
    assert (run["workflow"], run["conclusion"], run["url"]) == ("CI", "failure", RUN_URL)
    assert run["detail_unavailable"] == "gh_run_failed"
    assert out["failures"] == [] and out["needfix_drafts"] == []


def test_detail_timeout_and_missing_gh_are_named_per_run(repo, monkeypatch, capsys):
    _install(
        monkeypatch,
        FakeGh(
            [_row("CI", "completed", "failure", 12345)],
            view_error=subprocess.TimeoutExpired("gh", 60),
        ),
    )
    code, out = _run(capsys, "--ref", SHA)
    assert code == 0 and out["runs"][0]["detail_unavailable"] == "gh_timeout"

    _install(
        monkeypatch,
        FakeGh([_row("CI", "completed", "failure", 12345)], view_error=FileNotFoundError("gh")),
    )
    code, out = _run(capsys, "--ref", SHA)
    assert code == 0 and out["runs"][0]["detail_unavailable"] == "gh_not_found"


def test_a_red_row_without_a_run_id_is_reported_not_dropped(repo, monkeypatch, capsys):
    row = _row("CI", "completed", "failure", 1)
    row["url"] = "https://github.com/o/r/pull/9"
    fake = _install(monkeypatch, FakeGh([row]))

    code, out = _run(capsys, "--ref", SHA)

    assert code == 0 and out["state"] == "red"
    assert out["runs"][0]["detail_unavailable"] == "run_id_unavailable"
    assert [c[2] for c in fake.calls] == ["list"]


def test_a_failed_log_call_still_reports_the_failure_and_its_draft(repo, monkeypatch, capsys):
    class LogFails(FakeGh):
        def __call__(self, argv, **kwargs):
            if argv[0] == "gh" and "--log-failed" in argv:
                return subprocess.CompletedProcess(argv, 1, "", "log expired")
            return super().__call__(argv, **kwargs)

    _install(
        monkeypatch,
        LogFails(
            [_row("CI", "completed", "failure", 12345)],
            jobs=[_job(777, "Windows test", "failure", [("Run tests", "failure")])],
        ),
    )

    code, out = _run(capsys, "--ref", SHA)

    assert code == 0
    (failure,) = out["failures"]
    assert failure["excerpt"] == "" and failure["detail_unavailable"] == "gh_run_failed"
    (draft,) = out["needfix_drafts"]
    assert draft["title"] == "CI red: CI / Windows test / Run tests"


def test_at_most_five_failed_jobs_and_the_rest_are_counted(repo, monkeypatch, capsys):
    fake = _install(
        monkeypatch,
        FakeGh(
            [_row("CI", "completed", "failure", 12345)],
            jobs=[_job(700 + i, f"job {i}", "failure", [("step", "failure")]) for i in range(8)],
        ),
    )

    code, out = _run(capsys, "--ref", SHA)

    assert code == 0
    assert len(out["failures"]) == 5 and len(out["needfix_drafts"]) == 5
    assert out["omitted_failures"] == 3
    assert sum("--log-failed" in c for c in fake.calls) == 5


def test_excerpt_ends_at_the_first_error_line_and_is_bounded():
    lines = [f"job\tstep\t2026-03-01T10:00:00.0Z line {i}" for i in range(100)]
    lines.append("job\tstep\t2026-03-01T10:00:00.0Z ##[error]boom")
    lines += ["job\tpost\t2026-03-01T10:00:00.0Z cleanup", "job\tpost\t2026-03-01T10:00:00.0Z ##[error]late"]
    got = cf.excerpt_from_log("\n".join(lines), 5).splitlines()
    assert got == ["line 96", "line 97", "line 98", "line 99", "##[error]boom"]

    # No ##[error] line: the last max-lines lines.
    plain = "\n".join(f"l{i}" for i in range(50))
    assert cf.excerpt_from_log(plain, 5).splitlines() == [f"l{i}" for i in range(45, 50)]

    # Each line is capped at 400 characters and the excerpt at 8000, dropping
    # the OLDEST lines so the failing end survives.
    wide = "\n".join("x" * 900 + f"-{i}" for i in range(40)) + "\n##[error]end"
    capped = cf.excerpt_from_log(wide, 200)
    assert len(capped) <= 8000
    assert all(len(line) <= 400 for line in capped.splitlines())
    assert capped.splitlines()[-1] == "##[error]end"


def test_max_lines_is_clamped_to_five_and_two_hundred(repo, monkeypatch, capsys):
    jobs = [_job(777, "Windows test", "failure", [("Run tests", "failure")])]
    log = "\n".join(f"j\ts\t2026-03-01T10:00:00.0Z l{i}" for i in range(300)) + "\nj\ts\tt ##[error]x"
    _install(monkeypatch, FakeGh([_row("CI", "completed", "failure", 12345)], jobs=jobs, log=log))
    _, small = _run(capsys, "--ref", SHA, "--max-lines", "1")
    _, large = _run(capsys, "--ref", SHA, "--max-lines", "9999")
    assert len(small["failures"][0]["excerpt"].splitlines()) == 5
    assert len(large["failures"][0]["excerpt"].splitlines()) == 200


def test_recipe_is_in_the_catalogue_and_the_leaf_ids():
    recipe = next(r for r in mrt.CANONICAL_RECIPES if r.id == leaf.CI_FAILURES_RECIPE_ID)
    assert recipe.id == "aiworkhub.operator.ci_failures"
    assert recipe.task_kind is tr.TaskKind.SCAN
    assert recipe.risk_class is tr.RiskClass.NONE
    assert recipe.cache_policy is tr.CachePolicy.NEVER
    assert recipe.resource_bounds.max_runtime_seconds == 300
    assert not recipe.capabilities
    assert (recipe.id, "aiworkhub.recipes.ci_failures") in mrt.OPERATOR_SCRIPT_PATHS
    assert [t.text for t in recipe.argv if isinstance(t, tr.ArgvLiteral)] == [
        "python",
        "-m",
        "aiworkhub.recipes.ci_failures",
        "--ref",
        "--max-lines",
    ]
    catalogue = [
        r.id for r in mrt.CANONICAL_RECIPES if mrt.recipe_consumer(r.id) == mrt.RECIPE_CONSUMER_MANAGER
    ]
    assert list(leaf.OPERATOR_RECIPE_IDS) == catalogue
    assert recipe.id in catalogue
    assert importlib.import_module("aiworkhub.recipes.ci_failures") is cf
