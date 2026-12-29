"""NF-2026-03325: a job GitHub cancelled at its time limit names its cause and its rerun.

gh is always a stub here (``subprocess.run`` is replaced for argv[0] == "gh"; git stays
real), so nothing touches the network.
"""

from __future__ import annotations

import importlib.util
import json
import subprocess
from pathlib import Path
from typing import Any

import pytest

from aiworkhub import ci_status
from aiworkhub.recipes import ci_failures as cf

ROOT = Path(__file__).resolve().parents[1]
_SPEC = importlib.util.spec_from_file_location("release_ci_watch", ROOT / "scripts" / "release_ci_watch.py")
assert _SPEC is not None and _SPEC.loader is not None
rcw = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(rcw)

REAL_RUN = subprocess.run
SHA = "a" * 40
RUN_ID = 12345
RUN_URL = f"https://github.com/o/r/actions/runs/{RUN_ID}"
TIME_LIMIT = "The job has exceeded the maximum execution time of 20m0s"
RERUN = f"gh run rerun {RUN_ID} --failed"


def _job(job_id: int, name: str, conclusion: str, steps: list[tuple[str, str]] = []) -> dict[str, Any]:
    return {
        "databaseId": job_id,
        "name": name,
        "conclusion": conclusion,
        "url": f"{RUN_URL}/job/{job_id}",
        "steps": [{"name": n, "conclusion": c} for n, c in steps],
    }


def _note(level: str, message: str) -> dict[str, str]:
    return {"annotation_level": level, "message": message}


def _done(argv: list[str], out: str, code: int = 0, err: str = "") -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(argv, code, out, err)


class Gh:
    """Answers the gh calls collect makes: run view (jobs), run view --log-failed, api (annotations)."""

    def __init__(
        self,
        jobs: list[dict[str, Any]],
        *,
        log: str = "",
        annotations: list[dict[str, str]] | None = None,
        api_error: str = "",
    ) -> None:
        self.jobs = jobs
        self.log = log
        self.annotations = annotations or []
        self.api_error = api_error
        self.api_calls: list[list[str]] = []

    def __call__(self, argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        if argv[0] != "gh":
            return REAL_RUN(argv, **kwargs)
        if argv[1] == "api":
            self.api_calls.append(list(argv))
            if self.api_error:
                return _done(argv, "", 1, self.api_error)
            return _done(argv, json.dumps(self.annotations))
        if "--log-failed" in argv:
            return _done(argv, self.log)
        return _done(argv, json.dumps({"jobs": self.jobs}))


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    root = tmp_path / "repo"
    (root / ".aiworkhub").mkdir(parents=True)
    monkeypatch.chdir(root)
    ci_status.clear_cache()
    return root


def _install(monkeypatch: pytest.MonkeyPatch, gh: Gh) -> Gh:
    """One red CI run of ``SHA``; the job reads go to ``gh``."""

    def run_list(repo_root: Path, sha: str) -> tuple[int, str, str]:
        row = {
            "workflowName": "CI",
            "name": "CI",
            "status": "completed",
            "conclusion": "failure",
            "url": RUN_URL,
            "createdAt": "2026-03-01T10:00:00Z",
            "headSha": SHA,
        }
        return 0, json.dumps([row]), ""

    monkeypatch.setattr(subprocess, "run", gh)
    monkeypatch.setattr(ci_status, "_run_gh", run_list)
    return gh


def test_cancelled_job_with_empty_log_takes_the_time_limit_annotation(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    gh = _install(
        monkeypatch,
        Gh([_job(777, "Windows test", "cancelled")], annotations=[_note("failure", TIME_LIMIT)]),
    )

    payload = cf.collect(repo, SHA, 60)

    (failure,) = payload["failures"]
    assert failure["excerpt"] == TIME_LIMIT
    assert failure["job_conclusion"] == "cancelled"
    assert failure["rerun"] == RERUN
    assert "detail_unavailable" not in failure
    headline = rcw.red_headline(payload)
    assert "cancelled" in headline and TIME_LIMIT in headline
    assert gh.api_calls == [["gh", "api", "repos/{owner}/{repo}/check-runs/777/annotations"]]


def test_the_rerun_alone_names_the_command_and_advises_no_commit(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _install(
        monkeypatch,
        Gh(
            [_job(777, "Windows test", "cancelled"), _job(778, "Linux test", "timed_out")],
            annotations=[_note("failure", TIME_LIMIT)],
        ),
    )

    payload = cf.collect(repo, SHA, 60)

    assert rcw.rerun_commands(payload) == [RERUN]
    advice = rcw.rerun_advice(rcw.rerun_commands(payload))
    assert RERUN in advice and "same cut command" in advice
    assert "ordinary commits" not in advice
    assert f"rerun: {RERUN}" in rcw.red_report(payload)


def test_a_real_failure_beside_the_cancelled_job_keeps_today_advice(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _install(
        monkeypatch,
        Gh(
            [
                _job(777, "Windows test", "cancelled"),
                _job(778, "Linux test", "failure", [("Run tests", "failure")]),
            ],
            log="assert 1 == 2\n##[error]Process completed with exit code 1.",
            annotations=[_note("failure", TIME_LIMIT)],
        ),
    )

    payload = cf.collect(repo, SHA, 60)

    assert len(payload["failures"]) == 2
    assert all("rerun" not in failure for failure in payload["failures"])
    assert rcw.rerun_commands(payload) == []
    assert rcw.rerun_advice([]) == ""


def test_a_failed_annotation_read_changes_only_the_job_conclusion(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _install(
        monkeypatch,
        Gh(
            [_job(778, "Linux test", "failure", [("Run tests", "failure")])],
            log="",
            api_error="HTTP 403: Resource not accessible by integration",
        ),
    )

    payload = cf.collect(repo, SHA, 60)

    (failure,) = payload["failures"]
    assert failure == {
        "workflow": "CI",
        "job": "Linux test",
        "step": "Run tests",
        "url": f"{RUN_URL}/job/778",
        "excerpt": "",
        "job_conclusion": "failure",
    }
    assert rcw.rerun_commands(payload) == []


def test_a_cancelled_job_whose_annotation_read_fails_keeps_today_headline(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _install(
        monkeypatch,
        Gh([_job(777, "Windows test", "cancelled")], log="", api_error="HTTP 500: boom"),
    )

    payload = cf.collect(repo, SHA, 60)

    (failure,) = payload["failures"]
    assert failure["excerpt"] == "" and "detail_unavailable" not in failure
    assert rcw.red_headline(payload).endswith("(log unavailable: empty)")
