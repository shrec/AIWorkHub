"""NF-2026-03251: a failed git tracked-file listing is an environment fault.

``_tracked_repository_paths`` used to answer a failed or timed-out
``git ls-files`` with the empty set, so under load one failed listing failed a
sound candidate's validation.  It now retries a small bounded number of times
and then raises ``TrackedListingError``; a *successful* empty listing is still
the empty set; and the terminal classifier files the error as a validation
environment fault (provider-free replay, no candidate rework).
"""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any

import pytest

from aiworkhub import terminal_failure_classification as tfc
from aiworkhub import worker_workspace, worker_workspace_ext as ext
from aiworkhub.worker_workspace_native_seed import native_build_support
from aiworkhub.worker_workspace_path_segments import joined_path_segment_support


def _ok(stdout: str = "") -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(["git"], 0, stdout, "")


def _failed(returncode: int = 128, stderr: str = "fatal: boom") -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(["git"], returncode, "", stderr)


def _timeout() -> worker_workspace.GitCommandTimeout:
    return worker_workspace.GitCommandTimeout(
        phase="workspace_provision",
        argv=["git", "ls-files"],
        cwd=Path("."),
        timeout=30.0,
        pid=1,
        tree_terminated=True,
    )


class _Git:
    """A scripted ``worker_workspace._run``: one outcome per call, last repeats."""

    def __init__(self, outcomes: list[Any]) -> None:
        self.outcomes = outcomes
        self.calls = 0

    def __call__(self, argv: list[str], **_kwargs: Any) -> Any:
        outcome = self.outcomes[min(self.calls, len(self.outcomes) - 1)]
        self.calls += 1
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome


@pytest.fixture
def script(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(ext, "TRACKED_LISTING_RETRY_PAUSE_SECONDS", 0)

    def install(*outcomes: Any) -> _Git:
        git = _Git(list(outcomes))
        monkeypatch.setattr(worker_workspace, "_run", git)
        return git

    return install


def test_a_listing_that_fails_once_then_succeeds_gives_the_normal_result(script, tmp_path):
    git = script(_failed(), _ok("a.py\x00b.py\x00"))
    assert worker_workspace._tracked_repository_paths(tmp_path, ["a.py", "b.py"]) == {"a.py", "b.py"}
    assert git.calls == 2


def test_a_timeout_then_success_gives_the_normal_result(script, tmp_path):
    git = script(_timeout(), OSError("transient"), _ok("a.py\x00"))
    assert worker_workspace._tracked_repository_paths(tmp_path, ["a.py"]) == {"a.py"}
    assert git.calls == 3


def test_a_listing_that_keeps_failing_raises_the_typed_error(script, tmp_path):
    stderr = "x" * 10_000 + "\nfatal: unable to read index"
    git = script(_failed(128, stderr))
    with pytest.raises(ext.TrackedListingError) as caught:
        worker_workspace._tracked_repository_paths(tmp_path, [f"p{n}.py" for n in range(500)])
    error = caught.value
    assert isinstance(error, worker_workspace.WorkspaceError)
    assert git.calls == ext.TRACKED_LISTING_ATTEMPTS
    text = str(error)
    assert text.startswith(f"{ext.TRACKED_LISTING_FAILED}:command=git --literal-pathspecs ls-files")
    assert "exit_code=128" in text
    assert f"attempts={ext.TRACKED_LISTING_ATTEMPTS}" in text
    assert text.endswith("fatal: unable to read index")
    assert error.returncode == 128 and error.timeout is None
    # The 500 candidate paths never travel; the stderr tail is bounded.
    assert "p499.py" not in text
    assert len(error.stderr_tail) <= ext.TRACKED_LISTING_STDERR_TAIL_CHARS
    assert len(text) < 1024 and "\n" not in text


def test_a_listing_that_keeps_timing_out_names_the_timeout(script, tmp_path):
    git = script(_timeout())
    with pytest.raises(ext.TrackedListingError) as caught:
        worker_workspace._tracked_repository_paths(tmp_path, ["a.py"])
    assert "timeout=30" in str(caught.value) and "exit_code" not in str(caught.value)
    assert caught.value.timeout == 30.0
    assert git.calls == ext.TRACKED_LISTING_ATTEMPTS


def test_an_oserror_is_named_by_type(script, tmp_path):
    script(FileNotFoundError("git"))
    with pytest.raises(ext.TrackedListingError) as caught:
        worker_workspace._tracked_repository_paths(tmp_path, ["a.py"])
    assert "error=FileNotFoundError" in str(caught.value)


def test_an_empty_but_successful_listing_is_an_empty_set_not_an_error(script, tmp_path):
    git = script(_ok(""))
    assert worker_workspace._tracked_repository_paths(tmp_path, ["a.py"]) == set()
    assert git.calls == 1


def test_no_candidates_never_runs_git(script, tmp_path):
    git = script(_failed())
    assert worker_workspace._tracked_repository_paths(tmp_path, []) == set()
    assert git.calls == 0


def test_the_retry_pause_is_short_and_bounded():
    total = sum(
        ext.TRACKED_LISTING_RETRY_PAUSE_SECONDS * attempt
        for attempt in range(1, ext.TRACKED_LISTING_ATTEMPTS)
    )
    assert 2 <= ext.TRACKED_LISTING_ATTEMPTS <= 5
    assert total <= 5


def test_native_build_support_does_not_swallow_the_failure(script, tmp_path):
    script(_failed())
    with pytest.raises(ext.TrackedListingError):
        native_build_support(tmp_path, ["cmake -S . -B build"])


def test_joined_path_segments_do_not_swallow_the_failure(script, tmp_path):
    for name in ("package.json", "test/a.test.js", "a.css"):
        (tmp_path / name).parent.mkdir(exist_ok=True)
        (tmp_path / name).write_text("{}\n", encoding="utf-8")
    script(_failed())
    with pytest.raises(ext.TrackedListingError):
        joined_path_segment_support(tmp_path, ["test/a.test.js"])


def test_literal_assets_do_not_swallow_the_failure(script, tmp_path):
    (tmp_path / "data.txt").write_text("x\n", encoding="utf-8")
    (tmp_path / "test_a.py").write_text(
        "from pathlib import Path\n"
        "ROOT = Path(__file__).resolve().parents[0]\n"
        "p = Path(__file__).resolve().parent / 'data.txt'\n",
        encoding="utf-8",
    )
    script(_failed())
    with pytest.raises(ext.TrackedListingError):
        worker_workspace._resolve_literal_repository_assets(tmp_path, ["test_a.py"])


def test_the_token_the_classifier_names_is_the_one_the_error_mints():
    assert tfc._TRACKED_LISTING_FAILED == ext.TRACKED_LISTING_FAILED


@pytest.mark.parametrize(
    "stderr",
    ["", "fatal: not a git repository", "error: Permission denied", "forbidden unauthorized fatal"],
)
def test_the_error_is_a_validation_environment_fault_whatever_git_said(stderr):
    message = str(
        ext.TrackedListingError(argv=["git", "ls-files"], attempts=3, returncode=128, stderr=stderr)
    )
    signature = next(code for pattern, code in tfc._SIGNATURES if pattern.search(message))
    assert signature == tfc._TRACKED_LISTING_FAILED
    verdict = tfc.failure_disposition_from_substatus(
        terminal_substatus="validation_failed", reason=message
    )
    assert verdict["cause"] == tfc.CAUSE_VALIDATION_ENVIRONMENT
    assert verdict["cause_owner"] == tfc.CAUSE_OWNER_VALIDATION_ENVIRONMENT
    assert verdict["action"] == tfc.ACTION_VALIDATION_ONLY_REPLAY
    assert verdict["provider_launched"] is False
    assert verdict["candidate_bytes_preserved"] is True
    assert tfc._CAUSE_FAILURE_CATEGORY[verdict["cause"]] == tfc.FAILURE_CATEGORY_VALIDATION_ENVIRONMENT
