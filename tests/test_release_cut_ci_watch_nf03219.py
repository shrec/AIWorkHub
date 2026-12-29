"""NF-2026-03219: scripts/release_cut.py's ci-watch step follows the pushed release commit.

After every cut the manager polled ``gh run`` / ``gh release`` by hand until CI settled. The
step polls ``aiworkhub.recipes.ci_failures.collect`` (injected here) for the pushed commit and
says green, red with the failing workflow / job / step, or unsettled. NF-2026-03197: it runs
after the push of main alone and before the tag, which only a green CI gets; release-watch
then reads the tag's GitHub Release. No test waits, sleeps or reaches the network: the
collector, the clock and the sleep are injected, and the cuts run through
tests/test_release_cut.py's runner.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

import test_release_cut as base

release_cut = base.release_cut
watcher = release_cut._load_sibling("release_ci_watch")
SHA = base.RELEASE_SHA
SHORT = SHA[:12]
STEP = "ci-watch"
COMPLETED = "completed"


def _run(workflow: str, conclusion: str = "success", status: str = COMPLETED) -> dict[str, str]:
    return {"workflow": workflow, "status": status, "conclusion": conclusion, "url": f"https://x/{workflow}"}


def _green() -> dict[str, Any]:
    return {"state": "green", "sha": SHA, "runs": [_run("CI"), _run("Release")], "failures": []}


def _pending() -> dict[str, Any]:
    return {"state": "pending", "sha": SHA, "runs": [_run("CI", "", "in_progress")], "failures": []}


def _no_runs() -> dict[str, Any]:
    return {"state": "no_runs", "sha": SHA, "runs": [], "failures": []}


def _red(excerpt: str = "E   assert 1 == 2\n##[error]Process completed with exit code 1.") -> dict[str, Any]:
    failure = {
        "workflow": "CI",
        "job": "test (ubuntu)",
        "step": "Run Python tests",
        "url": "https://x/job",
        "excerpt": excerpt,
    }
    return {"state": "red", "sha": SHA, "runs": [_run("CI", "failure")], "failures": [failure]}


class Clock:
    """A clock only its sleep moves, so no test waits."""

    def __init__(self) -> None:
        self.now = 1000.0
        self.sleeps: list[float] = []

    def __call__(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


class Script:
    """A collector that answers from a script (the last answer repeats) and records its refs."""

    def __init__(self, *answers: Any) -> None:
        self.answers = list(answers)
        self.refs: list[str] = []

    def __call__(self, ref: str) -> Any:
        self.refs.append(ref)
        answer = self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]
        if isinstance(answer, Exception):
            raise answer
        return answer


class Releases:
    """A release probe answering from a script; the last answer repeats."""

    def __init__(self, *answers: str) -> None:
        self.answers = list(answers)
        self.calls = 0

    def __call__(self) -> tuple[str, str]:
        self.calls += 1
        answer = self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]
        return answer, "why" if answer == "unavailable" else ""


def _follow(collect: Any, release: Any, clock: Clock, *, bound: float = 300.0) -> dict[str, Any]:
    lines: list[str] = []
    result = watcher.follow(
        collect,
        release,
        ref=SHA,
        bound_seconds=bound,
        poll_seconds=60.0,
        clock=clock,
        sleep=clock.sleep,
        progress=lines.append,
    )
    result["progress"] = lines
    return result


# -- the polling loop ------------------------------------------------------------------


def test_pending_and_an_early_no_runs_are_polled_again_until_green_with_a_release() -> None:
    clock, script = Clock(), Script(_no_runs(), _pending(), _green())

    result = _follow(script, Releases(watcher.RELEASE_PUBLISHED), clock)

    assert result["verdict"] == "green" and result["polls"] == 3
    assert script.refs == [SHA] * 3
    assert clock.sleeps == [60.0, 60.0]
    assert [line.split(";")[0] for line in result["progress"]] == ["CI no_runs", "CI pending"]


def test_green_waits_for_a_release_that_is_missing_or_a_draft() -> None:
    clock, script = Clock(), Script(_green())
    release = Releases(watcher.RELEASE_MISSING, watcher.RELEASE_DRAFT, watcher.RELEASE_PUBLISHED)

    result = _follow(script, release, clock)

    assert result["verdict"] == "green" and release.calls == 3 and len(clock.sleeps) == 2


def test_red_is_reported_at_once_with_workflow_job_step_and_a_bounded_excerpt() -> None:
    clock = Clock()
    excerpt = "\n".join(f"line {number}" for number in range(500)) + "\n##[error]boom"

    result = _follow(Script(_red(excerpt)), Releases("missing"), clock)

    assert result["verdict"] == "red" and clock.sleeps == []
    headline = watcher.red_headline(result)
    assert headline.startswith("CI / test (ubuntu) / Run Python tests: ...")
    assert headline.endswith("##[error]boom") and "line 0 |" not in headline
    assert len(headline) < 300
    assert "line 0\n" in watcher.red_report(result)  # the log keeps the whole excerpt


def test_a_red_run_without_failure_detail_still_names_its_workflow() -> None:
    payload = _red()
    payload["failures"] = []
    payload["runs"][0]["detail_unavailable"] = "gh_timeout"

    headline = watcher.red_headline(_follow(Script(payload), Releases("missing"), Clock()))

    assert headline == "CI (failure, detail unavailable: gh_timeout)"


def test_the_bound_reports_unsettled_by_name_and_never_green() -> None:
    clock, script = Clock(), Script(_pending())

    result = _follow(script, Releases("missing"), clock, bound=300.0)

    assert result["verdict"] == "unsettled" and result["last"] == "CI pending"
    assert result["polls"] == 6 and sum(clock.sleeps) == 300.0
    assert all(pause <= 60.0 for pause in clock.sleeps)


def test_a_bound_shorter_than_one_poll_sleeps_only_what_is_left() -> None:
    clock = Clock()

    result = _follow(Script(_pending()), Releases("missing"), clock, bound=10.0)

    assert result["verdict"] == "unsettled" and clock.sleeps == [10.0]


def test_a_frozen_clock_cannot_poll_forever() -> None:
    script = Script(_pending())
    lines: list[str] = []

    result = watcher.follow(
        script,
        Releases("missing"),
        ref=SHA,
        bound_seconds=300.0,
        poll_seconds=60.0,
        clock=lambda: 5.0,
        sleep=lambda _seconds: None,
        progress=lines.append,
    )

    assert result["verdict"] == "unsettled" and len(script.refs) == 6


@pytest.mark.parametrize(
    ("answer", "verdict"),
    [
        ({"unavailable": "gh_not_found", "ref": SHA}, "unavailable"),
        (RuntimeError("boom"), "unavailable"),
        ("not a payload", "unavailable"),
        ({"state": "weird", "sha": SHA, "runs": []}, "unknown_state"),
    ],
)
def test_an_unreadable_or_unknown_answer_is_never_green(answer: Any, verdict: str) -> None:
    result = _follow(Script(answer), Releases("published"), Clock())

    assert result["verdict"] == verdict and result["reason"]


def test_an_unreadable_release_is_unavailable() -> None:
    result = _follow(Script(_green()), Releases("unavailable"), Clock())

    assert result["verdict"] == "unavailable" and result["reason"] == "why"


def test_a_single_unreadable_answer_does_not_end_the_watch() -> None:
    hang = {"unavailable": "gh_timeout", "ref": SHA}
    release = Releases("unavailable", watcher.RELEASE_PUBLISHED)

    result = _follow(Script(_pending(), hang, _pending(), hang, _green()), release, Clock(), bound=600.0)

    assert result["verdict"] == "green" and result["polls"] == 6
    assert result["progress"][1].startswith("unreadable (gh_timeout); poll 2")
    assert result["progress"][4].startswith("unreadable (why); poll 5")


def test_a_lasting_unreadable_state_is_unavailable_and_a_missing_gh_at_once() -> None:
    lasting = _follow(Script({"unavailable": "gh_timeout"}), None, Clock(), bound=6000.0)
    missing = _follow(Script({"unavailable": "gh_not_found"}), None, Clock(), bound=6000.0)

    assert (lasting["verdict"], lasting["reason"]) == ("unavailable", "gh_timeout")
    assert lasting["polls"] == watcher.FOLLOW_UNREADABLE_POLLS
    assert (missing["verdict"], missing["polls"]) == ("unavailable", 1)


# -- the step inside a cut ---------------------------------------------------------------


def _cut_with(
    root: Path,
    *args: str,
    collector: Any,
    runner: Any = None,
    clock: Clock | None = None,
) -> tuple[int, dict[str, Any], list[str], Any, Clock]:
    runner = runner if runner is not None else base.FakeRunner(root)
    clock = clock if clock is not None else Clock()
    lines: list[str] = []
    host = release_cut.Host(
        root=root,
        runner=runner,
        python="python",
        cpu_count=16,
        env={"PATH": "fake-bin"},
        is_windows=True,
        out=lines.append,
        ci_collector=collector,
        clock=clock,
        sleep=clock.sleep,
    )
    code = release_cut.main([base.VERSION, *args], host=host)
    return code, json.loads(lines[-1]), lines, runner, clock


def _step(summary: dict[str, Any]) -> dict[str, str]:
    return next(step for step in summary["steps"] if step["name"] == STEP)


def _release_answers(*answers: Any) -> Any:
    """A ``gh release view`` response that answers each call in turn; the last repeats."""

    queue = list(answers)

    def respond(_call: Any) -> Any:
        answer = queue.pop(0) if len(queue) > 1 else queue[0]
        if isinstance(answer, Exception):
            raise answer
        return answer

    return respond


def _runner(root: Path, **responses: Any) -> Any:
    return base.FakeRunner(root, {key.replace("_", " "): value for key, value in responses.items()})


def test_ci_watch_follows_the_push_of_main_and_comes_before_the_tag() -> None:
    # NF-2026-03197: push (main alone), ci-watch, tag, push-tag (the tag alone), release-watch.
    assert release_cut.STEPS[-5:] == ("push", STEP, "tag", "push-tag", "release-watch")
    assert STEP not in release_cut.CUT_STEPS
    assert release_cut.WATCH_STEPS == (STEP, "tag", "push-tag", "release-watch")


def test_without_push_the_step_does_not_run(tmp_path: Path) -> None:
    script = Script(_green())

    code, summary, _, runner, clock = _cut_with(base._repo(tmp_path), collector=script)

    assert code == 0, summary["reason"]
    assert _step(summary)["status"] == "skipped" and "--push not given" in _step(summary)["detail"]
    assert script.refs == [] and clock.sleeps == []
    assert not [call for call in runner.calls if call.argv[0] == "gh"]
    assert STEP not in summary["completed_steps"]


def test_green_and_a_published_release_finish_the_step_ok(tmp_path: Path) -> None:
    script = Script(_pending(), _green())

    code, summary, lines, runner, clock = _cut_with(base._repo(tmp_path), "--push", collector=script)

    assert code == 0, summary["reason"]
    assert summary["ok"] is True and summary["failed_step"] is None and summary["recovery"] is None
    detail = _step(summary)["detail"]
    assert _step(summary)["status"] == "ok" and STEP in summary["completed_steps"]
    assert f"CI green for {SHORT}" in detail and f"{base.TAG} is made next" in detail
    release = next(step for step in summary["steps"] if step["name"] == "release-watch")
    assert f"GitHub Release {base.TAG} published" in release["detail"]
    assert script.refs == [SHA, SHA] and clock.sleeps == [60.0]
    assert runner.labels == base.FULL_CUT
    assert any(line.startswith("wait") and "CI pending" in line for line in lines)


def test_the_step_starts_no_push_tag_release_or_rerun_of_its_own(tmp_path: Path) -> None:
    code, summary, _, runner, _ = _cut_with(
        base._repo(tmp_path), "--push", collector=Script(_pending(), _green())
    )

    assert code == 0, summary["reason"]
    # NF-2026-03197: ci-watch reads through the collector alone, so the push of main before it
    # and the tag step's HEAD check after it are adjacent commands.
    push = runner.labels.index("git push")
    assert runner.labels[push : push + 2] == ["git push", "git rev-parse HEAD"]
    assert runner.labels.count("git push") == 2 and runner.labels.count("git tag") == 1
    for call in runner.calls:
        assert not {"create", "delete", "rerun", "edit", "upload"} & set(call.argv[:3])
    assert runner.argv_of("gh release view") == [
        ("gh", "release", "view", base.TAG, "--json", "isDraft", "--jq", ".isDraft")
    ]


def test_a_red_run_fails_this_step_alone_naming_workflow_job_step_and_excerpt(tmp_path: Path) -> None:
    root = base._repo(tmp_path)
    excerpt = "\n".join(f"line {number}" for number in range(300)) + "\n##[error]boom"

    code, summary, _, runner, _ = _cut_with(root, "--push", collector=Script(_red(excerpt)))

    assert code == 1 and summary["failed_step"] == STEP and summary["ok"] is False
    statuses = base._statuses(summary)
    # NF-2026-03197: main is pushed, but a red CI leaves no tag, so the version stays free.
    assert statuses["push"] == "ok" and statuses[STEP] == "failed" and statuses["tag"] == "not_run"
    reason = summary["reason"]
    assert f"CI red for {SHORT}" in reason and f"{base.VERSION} stays free" in reason
    assert "CI / test (ubuntu) / Run Python tests" in reason
    assert reason.endswith("##[error]boom") and len(reason) <= release_cut.MAX_LINE_CHARS
    assert "stays free" in summary["recovery"] and "git reset" not in summary["recovery"]
    log = root / ".scratch" / "release" / base.VERSION / f"{STEP}.log"
    assert "line 0\n" in log.read_text(encoding="utf-8")
    assert "git tag" not in runner.labels and runner.labels.count("git push") == 1
    assert "gh release view" not in runner.labels  # a red run needs no Release


def test_the_bound_fails_the_step_as_unsettled_never_green(tmp_path: Path) -> None:
    script = Script(_pending())

    code, summary, _, _, clock = _cut_with(
        base._repo(tmp_path), "--push", "--ci-watch-minutes", "3", collector=script
    )

    assert code == 1 and summary["failed_step"] == STEP
    reason = summary["reason"]
    assert reason.startswith(f"unsettled: CI of {SHORT} ({base.TAG})") and "after 3 min" in reason
    assert "last: CI pending" in reason and "CI green" not in reason
    assert len(script.refs) == 4 and clock.sleeps == [60.0, 60.0, 60.0]


def test_green_without_a_published_release_is_unsettled(tmp_path: Path) -> None:
    missing = base.Completed(1, "", "release not found\n")
    runner = _runner(tmp_path, gh_release_view=_release_answers(missing))

    code, summary, _, _, clock = _cut_with(
        base._repo(tmp_path),
        "--push",
        "--ci-watch-minutes",
        "2",
        collector=Script(_green()),
        runner=runner,
    )

    # NF-2026-03197: release-watch, after the tag and its push, waits for the Release.
    assert code == 1 and summary["failed_step"] == "release-watch"
    assert "last: CI green, GitHub Release missing" in summary["reason"]
    assert len(clock.sleeps) == 2


def test_a_release_that_appears_while_polling_finishes_ok(tmp_path: Path) -> None:
    missing, draft, published = (
        base.Completed(1, "", "release not found\n"),
        base.Completed(0, "true\n"),
        base.Completed(0, "false\n"),
    )
    runner = _runner(base._repo(tmp_path), gh_release_view=_release_answers(missing, draft, published))

    code, summary, _, runner, clock = _cut_with(
        tmp_path, "--push", collector=Script(_green()), runner=runner
    )

    assert code == 0, summary["reason"]
    assert _step(summary)["status"] == "ok" and runner.labels.count("gh release view") == 3
    assert clock.sleeps == [60.0, 60.0]


@pytest.mark.parametrize(
    "collector",
    [
        Script({"unavailable": "gh_not_found", "ref": SHA}),
        Script({"unavailable": "gh_unauthenticated", "ref": SHA}),
        Script({"unavailable": "no_github_remote", "ref": SHA}),
    ],
)
def test_a_ci_state_nobody_could_read_fails_the_step_and_makes_no_tag(
    tmp_path: Path, collector: Script
) -> None:
    code, summary, _, runner, _ = _cut_with(base._repo(tmp_path), "--push", collector=collector)

    # NF-2026-03197: the tag waits for a green CI, so an unreadable one is no skip.
    assert code == 1 and summary["failed_step"] == STEP
    step = _step(summary)
    reason = collector.answers[0]["unavailable"]
    assert step["status"] == "failed" and f"unavailable ({reason})" in step["detail"]
    assert "git tag" not in runner.labels and runner.labels.count("git push") == 1


@pytest.mark.parametrize(
    ("response", "named"),
    [
        (FileNotFoundError("gh"), "gh_not_found"),
        (base.Completed(1, "", "To get started with GitHub CLI, please run: gh auth login\n"), "gh auth login"),
        (base.Completed(0, "maybe\n"), "answered"),
    ],
)
def test_an_unreadable_release_fails_release_watch_naming_why(
    tmp_path: Path, response: Any, named: str
) -> None:
    runner = _runner(tmp_path, gh_release_view=_release_answers(response))

    code, summary, _, _, _ = _cut_with(
        base._repo(tmp_path), "--push", collector=Script(_green()), runner=runner
    )

    # NF-2026-03197: the tag is pushed by then, and a rerun of the same command continues here.
    assert code == 1 and summary["failed_step"] == "release-watch"
    assert named in summary["reason"] and "continue at release-watch" in summary["reason"]


def test_a_missing_src_fails_the_step_and_makes_no_tag(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    original = release_cut._src_module

    def refused(name: str) -> Any:
        if name == "aiworkhub.recipes.ci_failures":
            raise ModuleNotFoundError(f"No module named {name!r}")
        return original(name)

    monkeypatch.setattr(release_cut, "_src_module", refused)

    code, summary, _, runner, _ = _cut_with(base._repo(tmp_path), "--push", collector=None)

    # NF-2026-03197: no CI read is no green one, so no tag.
    assert code == 1 and summary["failed_step"] == STEP
    assert "aiworkhub.recipes.ci_failures cannot be imported" in _step(summary)["detail"]
    assert "git tag" not in runner.labels


def test_minutes_zero_with_push_is_refused_before_any_step_runs(tmp_path: Path) -> None:
    script = Script(_green())

    code, summary, _, runner, _ = _cut_with(
        base._repo(tmp_path), "--push", "--ci-watch-minutes", "0", collector=script
    )

    # NF-2026-03197: a bound of 0 reads no CI, and with --push the tag waits for a green one.
    assert code == 1 and summary["failed_step"] == "gh"
    assert "--ci-watch-minutes 0" in summary["reason"]
    assert runner.calls == [] and script.refs == []
    statuses = base._statuses(summary)
    assert {statuses[name] for name in release_cut.STEPS if name != "gh"} == {"not_run"}


def test_a_dry_run_plans_the_step_and_starts_nothing(tmp_path: Path) -> None:
    script = Script(_green())

    code, summary, lines, runner, _ = _cut_with(
        base._repo(tmp_path), "--dry-run", "--push", collector=script
    )

    assert code == 0, summary["reason"]
    assert _step(summary)["status"] == "planned" and script.refs == []
    assert "gh release view" not in runner.labels
    plan = next(line for line in lines if line.startswith(f"plan    {STEP}:"))
    assert "reads only" in plan and "up to 90 min" in plan


@pytest.mark.parametrize("first", [_red(), _pending()], ids=["red", "unsettled"])
def test_a_rerun_after_a_red_or_unsettled_watch_continues_at_ci_watch(
    tmp_path: Path, first: dict[str, Any]
) -> None:
    root = base._repo(tmp_path)
    code, summary, _, runner, _ = _cut_with(
        root, "--push", "--ci-watch-minutes", "2", collector=Script(first)
    )
    assert code == 1 and summary["failed_step"] == STEP and "git tag" not in runner.labels
    record = root / ".scratch" / "release" / base.VERSION / release_cut.CONTINUATION_RECORD
    held = json.loads(record.read_text(encoding="utf-8"))
    assert held["release_commit"] == SHA and held["finished"] == ["receipt", "store_check", "push"]

    green = Script(_green())
    code, summary, _, runner, _ = _cut_with(
        root, "--push", "--ci-watch-minutes", "2", collector=green
    )

    assert code == 0, summary["reason"]
    statuses = base._statuses(summary)
    before = release_cut.STEPS[: release_cut.STEPS.index(STEP)]
    assert {statuses[name] for name in before} == {"skipped"}
    assert {statuses[name] for name in release_cut.WATCH_STEPS} == {"ok"}
    assert f"continuing at {STEP}" in next(
        step["detail"] for step in summary["steps"] if step["name"] == "push"
    )
    # NF-2026-03197: the record's checks (HEAD, the tag), then the tag, its push alone and the
    # Release read: no push of main, commit, suite or receipt again.
    assert runner.labels == [
        "git rev-parse HEAD",
        "git rev-parse",
        "git rev-parse HEAD",
        "git rev-parse",
        "git tag",
        "git push",
        "gh release view",
    ]
    assert runner.argv_of("git push") == [("git", "push", "origin", f"refs/tags/{base.TAG}")]
    assert green.refs == [SHA] and not record.exists()


def test_a_rerun_whose_tag_moved_does_not_resume(tmp_path: Path) -> None:
    root = base._repo(tmp_path)
    code, _, _, _, _ = _cut_with(root, "--push", collector=Script(_red()))
    assert code == 1
    moved = base.FakeRunner(root, {"git rev-parse": base.Completed(0, f"{'f' * 40}\n")})
    green = Script(_green())

    code, summary, _, runner, _ = _cut_with(root, "--push", collector=green, runner=moved)

    assert code == 1 and summary["failed_step"] != STEP
    assert green.refs == [] and not {"git push", "git tag", "gh release view"} & set(runner.labels)


def test_a_rerun_without_push_never_resumes(tmp_path: Path) -> None:
    root = base._repo(tmp_path)
    assert _cut_with(root, "--push", collector=Script(_red()))[0] == 1
    runner = base.FakeRunner(root, {"git rev-parse": base.Completed(0, f"{SHA}\n")})

    code, summary, _, _, _ = _cut_with(root, collector=Script(_green()), runner=runner)

    assert code == 1 and summary["failed_step"] == "version"


# -- the option -------------------------------------------------------------------------


def test_the_option_defaults_to_ninety_minutes_and_accepts_zero() -> None:
    parser = release_cut._parser()

    assert parser.parse_args(["1.2.3"]).ci_watch_minutes == 90.0
    assert parser.parse_args(["1.2.3", "--ci-watch-minutes", "0"]).ci_watch_minutes == 0.0
    assert parser.parse_args(["1.2.3", "--ci-watch-minutes", "0.5"]).ci_watch_minutes == 0.5
    assert release_cut.Options(version="1.2.3").ci_watch_minutes == 90.0


@pytest.mark.parametrize("value", ["--ci-watch-minutes=-5", "--ci-watch-minutes=abc", "--ci-watch-minutes=nan", "--ci-watch-minutes=inf"])
def test_the_option_refuses_a_negative_or_non_finite_bound(value: str) -> None:
    with pytest.raises(SystemExit):
        release_cut._parser().parse_args(["1.2.3", value])
