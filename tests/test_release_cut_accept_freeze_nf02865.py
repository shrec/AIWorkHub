"""NF-2026-02865: a release cut refuses to tag once HEAD moved off the release commit.

An accept (manual or auto) that lands between the release commit and ``git tag`` would
ship under the tag untested by the cut and absent from its notes. The tag step re-reads
HEAD and fails with the named reason ``release_cut_in_progress`` instead of tagging.
"""

from __future__ import annotations

import importlib.abc
import importlib.machinery
import importlib.util
import sys
from pathlib import Path
from typing import Any, Sequence
from unittest import mock

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
RELEASE = "a" * 40
MOVED = "b" * 40


class _EmptyLoader(importlib.abc.Loader):
    def exec_module(self, module: Any) -> None:
        return None


def _load_release_cut() -> Any:
    """scripts/release_cut.py by path; a checkout without its sibling release_metadata.py
    (a sparse one) gets an empty stand-in, which the tag step never reads."""

    real = importlib.util.spec_from_file_location

    def spec_from_file_location(name: str, location: Any = None, **kwargs: Any) -> Any:
        if location is not None and Path(location).name == "release_metadata.py":
            if not Path(location).is_file():
                return importlib.machinery.ModuleSpec(name, _EmptyLoader())
        return real(name, location, **kwargs)

    path = REPO_ROOT / "scripts" / "release_cut.py"
    spec = real("release_cut_nf02865", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    with mock.patch.object(importlib.util, "spec_from_file_location", spec_from_file_location):
        spec.loader.exec_module(module)
    return module


release_cut = _load_release_cut()


class _Git:
    """A runner that answers ``git rev-parse HEAD`` with ``head`` and records every argv."""

    def __init__(self, head: str, *, head_exit: int = 0) -> None:
        self.head = head
        self.head_exit = head_exit
        self.calls: list[list[str]] = []

    def __call__(
        self, argv: Sequence[str], *, cwd: Path, env: Any = None, timeout: float | None = None
    ) -> Any:
        self.calls.append(list(argv))
        if list(argv[1:]) == list(release_cut.HEAD_COMMIT_ARGS):
            return release_cut.Completed(self.head_exit, f"{self.head}\n", "")
        if list(argv[1:2]) == ["rev-parse"] and str(argv[-1]).startswith("refs/tags/"):
            return release_cut.Completed(1, "", "")  # NF-2026-03197: no tag names a commit yet
        return release_cut.Completed(0, "", "")

    @property
    def tagged(self) -> bool:
        return any(call[1:2] == ["tag"] for call in self.calls)


def _cut(runner: _Git, release_commit: str | None) -> Any:
    host = release_cut.Host(
        root=REPO_ROOT,
        runner=runner,
        python=sys.executable,
        cpu_count=4,
        env={},
        is_windows=False,
        out=lambda _line: None,
    )
    cut = release_cut.ReleaseCut(release_cut.Options(version="9.9.0"), host)
    cut.release_commit = release_commit
    return cut


def test_tag_step_tags_when_head_is_the_release_commit() -> None:
    runner = _Git(RELEASE)
    detail = _cut(runner, RELEASE)._step_tag()
    assert detail == "tagged v9.9.0"
    assert ["git", "tag", "v9.9.0"] in runner.calls


def test_tag_step_refuses_when_an_accept_moved_head() -> None:
    runner = _Git(MOVED)
    with pytest.raises(release_cut.StepFailed) as refusal:
        _cut(runner, RELEASE)._step_tag()
    text = str(refusal.value)
    assert "release_cut_in_progress" in text
    assert RELEASE in text and MOVED in text
    assert not runner.tagged


def test_push_step_refuses_when_an_accept_moved_head() -> None:
    # NF-2026-03197: main is pushed before the tag, so the push asks the same question.
    runner = _Git(MOVED)
    cut = _cut(runner, RELEASE)
    cut.options = release_cut.Options(version="9.9.0", push=True)
    with pytest.raises(release_cut.StepFailed, match="release_cut_in_progress") as refusal:
        cut._step_push()
    assert MOVED in str(refusal.value) and "main not pushed" in str(refusal.value)
    assert not any(call[1:2] == ["push"] for call in runner.calls)


def test_tag_step_refuses_without_a_recorded_release_commit() -> None:
    runner = _Git(RELEASE)
    for recorded in (None, "'release: 9.9.0'"):
        with pytest.raises(release_cut.StepFailed, match="release_cut_in_progress"):
            _cut(runner, recorded)._step_tag()
    assert not runner.tagged


def test_tag_step_never_tags_on_an_unreadable_head() -> None:
    runner = _Git("", head_exit=128)
    with pytest.raises(release_cut.StepFailed):
        _cut(runner, RELEASE)._step_tag()
    assert not runner.tagged


def test_reason_name_is_the_named_constant() -> None:
    assert release_cut.RELEASE_CUT_HEAD_MOVED == "release_cut_in_progress"


# NF-2026-03054: the same refusal between the start of host_tests and the release commit.


def _tested(runner: _Git, tested_head: str | None) -> Any:
    cut = _cut(runner, None)
    cut.tested_head = tested_head
    return cut


def _only_head_reads(runner: _Git) -> bool:
    return all(call[1:] == list(release_cut.HEAD_COMMIT_ARGS) for call in runner.calls)


@pytest.mark.parametrize("step", ["_step_package", "_step_commit"])
def test_step_refuses_when_an_accept_moved_head_since_host_tests(step: str) -> None:
    runner = _Git(MOVED)
    with pytest.raises(release_cut.StepFailed) as refusal:
        getattr(_tested(runner, RELEASE), step)()
    text = str(refusal.value)
    assert "release_cut_in_progress" in text
    assert RELEASE in text and MOVED in text
    # Only the HEAD read ran: no npm package, no git commit.
    assert len(runner.calls) == 1 and _only_head_reads(runner)


def test_steps_pass_the_check_when_head_is_the_commit_host_tests_started_on() -> None:
    runner = _Git(RELEASE)
    cut = _tested(runner, RELEASE)
    cut._refuse_untested_head("the package")
    cut._refuse_untested_head("the release commit")
    assert len(runner.calls) == 2 and _only_head_reads(runner)


@pytest.mark.parametrize("step", ["_step_package", "_step_commit"])
def test_step_refuses_without_a_recorded_host_tests_head(step: str) -> None:
    # A fresh run holds no value of an earlier one, so a rerun starts from host_tests again.
    runner = _Git(RELEASE)
    with pytest.raises(release_cut.StepFailed, match="release_cut_in_progress"):
        getattr(_tested(runner, None), step)()
    assert not runner.calls


def test_host_tests_records_the_head_per_run() -> None:
    runner = _Git(MOVED)
    cut = _tested(runner, RELEASE)
    # The step stops at the lane decision; the scratch directory is never made for real.
    with mock.patch.object(Path, "mkdir"), mock.patch.object(
        release_cut.ReleaseCut, "_decide_test_lane", side_effect=RuntimeError
    ):
        with pytest.raises(RuntimeError):
            cut._step_host_tests()
    assert cut.tested_head == MOVED
