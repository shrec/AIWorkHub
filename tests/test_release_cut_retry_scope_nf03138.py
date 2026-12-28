"""NF-2026-03138: a retry runs only failed and impacted host tests; the replays run once.

Measured at the 0.13.50 cut: one untracked document passed through --allow-dirty voided the
host suite's records (no resume entry, a progress header with since=null), so each of three
retries ran the whole host suite (39 min; 1853 files / 40124 tests where the impact selection
was 417 files / 12619 tests), and the first-contact replays (984 s + 244 s + 110 s) ran before
every attempt. An untracked --allow-dirty path now keys the host suite's records by its bytes'
sha256 instead, and the replays run once, in the cut step first_contact_replay after both
suites passed.

The resume tests drive scripts/release_cut.py through the fake runner and injected selector
of tests/test_release_cut_incremental_nf00976.py, the replay tests through
tests/test_release_cut.py's, which knows the canary's argv: no pytest, WSL, git or canary runs.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

import test_release_cut as base
from test_release_cut_incremental_nf00976 import (  # noqa: F401  (_no_git is an autouse fixture)
    FAILS_ALONE_TOO,
    FULL_REASON,
    HOST_FAILURE,
    HOST_NODE,
    IMPACT_BASE,
    IMPACT_MODULE,
    IMPACT_NODE,
    INVARIANT_TESTS,
    NORMAL,
    SINCE,
    VERSION,
    Completed,
    FakeRunner,
    Selector,
    _after_basetemp,
    _cut,
    _entries,
    _full_then_alone,
    _no_git,
    _release_files,
    _repo,
    _selection,
    _write,
    release_cut,
)

# The untracked owner document passed through --allow-dirty, and a second one.
DOC = "docs/RELEASE_NOTES_DRAFT.md"
OTHER = "docs/ANOTHER_DRAFT.md"
DOC_TEXT = "# draft\n"
FULL = ["tests"]
MISMATCH = "host_tests_resume_skipped:inputs_digest_mismatch"
# What a resume record entry's inputs held before this change; a cut without --allow-dirty
# paths still writes exactly these.
INPUT_KEYS = {"step", "version", "base_tag", "python", "timeout", "since", "failed"}
PASSED_NODE = "tests/test_a.py::test_passed_before_the_stop"


def _dirty(*paths: str, held: tuple[str, ...] = (), ls_tree: Any = None) -> dict[str, Any]:
    """Fake answers for ``paths`` dirty: git status lists them, ls-tree names ``held``."""

    tree = ls_tree if ls_tree is not None else Completed(0, "".join(f"{p}\0" for p in held))
    return {
        "git status": Completed(0, "".join(f"?? {path}\0" for path in paths)),
        "git ls-tree": tree,
    }


def _host_targets(runner: FakeRunner) -> list[str]:
    return _after_basetemp(runner.argv_of("pytest")[0])


def _progress_header(root: Path) -> Any:
    path = root / ".scratch" / "release" / VERSION / release_cut._progress_name("host_tests")
    record, why = release_cut._node_progress().read_record(path)
    assert record is not None, why
    return record


def _failed_host_cut_with(root: Path, responses: dict[str, Any]) -> dict[str, Any]:
    """Cut VERSION with --allow-dirty docs and a host node that fails alone too."""

    runner = FakeRunner(
        root, {**responses, "pytest": _full_then_alone(HOST_FAILURE, FAILS_ALONE_TOO)}
    )
    selector = Selector({IMPACT_BASE: _selection(full=FULL_REASON)})
    code, summary = _cut(root, "--allow-dirty", "docs", runner=runner, selector=selector)
    assert code == 1 and summary["failed_step"] == "host_tests", summary["reason"]
    _release_files(root)  # the recovery line's checkout of what the bump rewrote
    return summary


def _rerun(root: Path, responses: dict[str, Any]) -> tuple[int, dict[str, Any], FakeRunner]:
    runner = FakeRunner(root, responses)
    selector = Selector(
        {
            IMPACT_BASE: _selection(full=FULL_REASON),
            SINCE: _selection(changed=(IMPACT_MODULE, DOC)),
        }
    )
    code, summary = _cut(root, "--allow-dirty", "docs", runner=runner, selector=selector)
    return code, summary, runner


# -- PART 1: an untracked --allow-dirty path keeps the host suite's records --------------


def test_a_failed_host_suite_with_an_untracked_path_resumes_with_failed_and_impacted_tests(
    tmp_path: Path,
) -> None:
    root = _repo(tmp_path)
    _write(root / DOC, DOC_TEXT)

    _failed_host_cut_with(root, _dirty(DOC))

    entry = _entries(root)["host_tests"]
    inputs = entry["inputs"]
    assert inputs["since"] == SINCE  # HEAD's commit: the cut failed before its commit step
    assert inputs["failed"] == [HOST_NODE]
    assert inputs["untracked"] == {DOC: hashlib.sha256(DOC_TEXT.encode()).hexdigest()}
    assert entry["inputs_digest"] == release_cut._resume_digest(inputs)

    code, summary, runner = _rerun(root, _dirty(DOC))

    assert code == 0, summary["reason"]
    targets = _host_targets(runner)
    # The node that failed, plus the impact selection since HEAD's commit; DOC selects nothing.
    assert sorted(targets) == sorted({HOST_NODE, IMPACT_NODE, *INVARIANT_TESTS})
    assert targets != FULL
    # One answer of git per cut: the resume inputs and the selection since SINCE share it.
    assert len(runner.argv_of("git ls-tree")) == 1
    selection = summary["test_selection"]
    assert selection["lane"] == release_cut.LANE_RESUME
    assert f"host_tests_resumed:since:{SINCE[:12]}:failed:1" in selection["fallback_reason"]
    assert "host_tests_resume_skipped" not in selection["fallback_reason"]


def _stopped_host_run(call: tuple[str, ...]) -> Any:
    """A whole-suite host run that streams one passed node, then stops without a verdict."""

    prefix = f"{release_cut.NODE_PROGRESS_OPTION}="
    (value,) = [token[len(prefix) :] for token in call if token.startswith(prefix)]
    plugin = release_cut._node_progress().NodeProgress(Path(value), reports=True)
    plugin.pytest_collection_finish(SimpleNamespace(items=[1, 2]))
    plugin.pytest_runtest_logstart(PASSED_NODE)
    for when in ("call", "teardown"):  # a node finishes with its teardown report
        plugin.pytest_runtest_logreport(
            SimpleNamespace(nodeid=PASSED_NODE, outcome="passed", when=when)
        )
    plugin.close()
    return Completed(2, "!!!!! KeyboardInterrupt !!!!!\n")


def test_a_host_run_stopped_before_its_verdict_names_a_commit_and_the_rerun_carries_it(
    tmp_path: Path,
) -> None:
    root = _repo(tmp_path)
    _write(root / DOC, DOC_TEXT)
    runner = FakeRunner(root, {**_dirty(DOC), "pytest": _stopped_host_run})
    selector = Selector({IMPACT_BASE: _selection(full=FULL_REASON)})
    code, summary = _cut(root, "--allow-dirty", "docs", runner=runner, selector=selector)
    assert code == 1 and summary["failed_step"] == "host_tests", summary["reason"]
    _release_files(root)

    record = _progress_header(root)
    assert record.inputs["since"] == SINCE
    assert PASSED_NODE in record.passed

    code, summary, runner = _rerun(root, _dirty(DOC))

    assert code == 0, summary["reason"]
    reason = summary["test_selection"]["fallback_reason"]
    assert f"host_tests_progress_resumed:since:{SINCE[:12]}:passed:1" in reason
    assert "host_tests_progress_skipped" not in reason
    assert list(_progress_header(root).carried) == [PASSED_NODE]


@pytest.mark.parametrize("change", ["bytes_changed", "deleted", "another_added"])
def test_a_changed_untracked_set_runs_the_normal_selection_naming_the_mismatch(
    tmp_path: Path, change: str
) -> None:
    root = _repo(tmp_path)
    _write(root / DOC, DOC_TEXT)
    _failed_host_cut_with(root, _dirty(DOC))
    assert "host_tests" in _entries(root)

    if change == "bytes_changed":
        _write(root / DOC, "# draft, edited\n")
        responses = _dirty(DOC)
    elif change == "deleted":
        (root / DOC).unlink()
        responses = {"git status": Completed(0, "")}
    else:
        _write(root / OTHER, "# another\n")
        responses = _dirty(DOC, OTHER)

    code, summary, runner = _rerun(root, responses)

    assert code == 0, summary["reason"]
    assert _host_targets(runner) == FULL
    reason = summary["test_selection"]["fallback_reason"]
    assert reason.startswith(NORMAL)
    assert MISMATCH in reason
    assert summary["test_selection"]["lane"] == release_cut.LANE_FULL_SUITE


def test_adding_a_first_untracked_path_between_the_cuts_is_a_mismatch_too(
    tmp_path: Path,
) -> None:
    root = _repo(tmp_path)
    runner = FakeRunner(root, {"pytest": _full_then_alone(HOST_FAILURE, FAILS_ALONE_TOO)})
    code, summary = _cut(
        root, runner=runner, selector=Selector({IMPACT_BASE: _selection(full=FULL_REASON)})
    )
    assert code == 1 and summary["failed_step"] == "host_tests", summary["reason"]
    _release_files(root)
    _write(root / DOC, DOC_TEXT)

    code, summary, runner = _rerun(root, _dirty(DOC))

    assert code == 0, summary["reason"]
    assert _host_targets(runner) == FULL
    assert MISMATCH in summary["test_selection"]["fallback_reason"]


@pytest.mark.parametrize(
    "ls_tree",
    [Completed(0, f"{DOC}\0"), Completed(128, "", "fatal: not a git repository\n")],
    ids=["head_holds_it", "ls_tree_fails"],
)
def test_a_held_path_or_a_failed_ls_tree_keeps_todays_fail_closed_behaviour(
    tmp_path: Path, ls_tree: Any
) -> None:
    root = _repo(tmp_path)
    _write(root / DOC, DOC_TEXT)
    runner = FakeRunner(
        root,
        {**_dirty(DOC, ls_tree=ls_tree), "pytest": _full_then_alone(HOST_FAILURE, FAILS_ALONE_TOO)},
    )
    selector = Selector({IMPACT_BASE: _selection(full=FULL_REASON)})

    code, summary = _cut(root, "--allow-dirty", "docs", runner=runner, selector=selector)

    assert code == 1 and summary["failed_step"] == "host_tests", summary["reason"]
    assert "host_tests" not in _entries(root)
    assert "the host suite ran with 1 --allow-dirty path(s) dirty" in summary["recovery"]
    assert _progress_header(root).inputs["since"] is None
    # One answer of git per cut: header, inputs and record all read it.
    assert len(runner.argv_of("git ls-tree")) == 1


def test_an_unreadable_untracked_path_is_vouched_for_by_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _repo(tmp_path)
    _write(root / DOC, DOC_TEXT)
    monkeypatch.setattr(release_cut.ReleaseCut, "_untracked_digests", lambda _self: None)

    summary = _failed_host_cut_with(root, _dirty(DOC))

    assert "host_tests" not in _entries(root)
    assert "--allow-dirty path(s) dirty" in summary["recovery"]
    assert _progress_header(root).inputs["since"] is None


def test_records_written_without_allow_dirty_paths_keep_their_inputs_digest(
    tmp_path: Path,
) -> None:
    root = _repo(tmp_path)
    runner = FakeRunner(root, {"pytest": _full_then_alone(HOST_FAILURE, FAILS_ALONE_TOO)})
    code, summary = _cut(
        root, runner=runner, selector=Selector({IMPACT_BASE: _selection(full=FULL_REASON)})
    )
    assert code == 1 and summary["failed_step"] == "host_tests", summary["reason"]

    entry = _entries(root)["host_tests"]
    assert set(entry["inputs"]) == INPUT_KEYS
    legacy = {
        "step": "host_tests",
        "version": VERSION,
        "base_tag": IMPACT_BASE,
        "python": "python",
        "timeout": release_cut.PYTEST_TIMEOUT_SECONDS,
        "since": SINCE,
        "failed": [HOST_NODE],
    }
    assert entry["inputs"] == legacy
    assert entry["inputs_digest"] == release_cut._resume_digest(legacy)
    assert runner.argv_of("git ls-tree") == []


# -- PART 2: the first-contact replays run once, after both suites ----------------------


def test_first_contact_replay_sits_after_wsl_tests_and_before_the_receipt() -> None:
    cut = base.release_cut.CUT_STEPS
    assert cut.index("first_contact_replay") == cut.index("wsl_tests") + 1
    assert cut.index("receipt") == cut.index("first_contact_replay") + 1
    assert "first_contact" in base.release_cut.PREFLIGHT_STEPS


@pytest.mark.parametrize("failing", ["pytest", "wsl pytest"])
def test_a_cut_whose_suite_fails_runs_no_replay(tmp_path: Path, failing: str) -> None:
    root = base._with_baselines(base._repo(tmp_path), "py-x")
    runner = base.FakeRunner(root, {failing: base.Completed(2, "", "usage error\n")})

    code, summary, _, runner = base._cut(root, runner=runner)

    assert code == 1
    assert summary["failed_step"] == ("host_tests" if failing == "pytest" else "wsl_tests")
    assert base._statuses(summary)["first_contact"] == "ok"
    assert base._statuses(summary)["first_contact_replay"] == "not_run"
    assert "first_contact" not in runner.labels


def test_the_preflight_step_replays_nothing_and_the_replays_follow_both_suites(
    tmp_path: Path,
) -> None:
    root = base._with_baselines(base._repo(tmp_path), "py-x")

    code, summary, _, runner = base._cut(root)

    assert code == 0, summary["reason"]
    labels = runner.labels
    assert labels.count("first_contact") == 1
    replay = labels.index("first_contact")
    assert labels.index("pytest") < labels.index("wsl pytest") < replay
    assert replay < labels.index("receipt record")
    detail = next(s["detail"] for s in summary["steps"] if s["name"] == "first_contact")
    assert "nothing replayed" in detail


@pytest.mark.parametrize("flags", [(), ("--dry-run",)])
def test_a_missing_clone_still_fails_the_preflight_before_the_bump(
    tmp_path: Path, flags: tuple[str, ...]
) -> None:
    root = base._with_baselines(base._repo(tmp_path), "py-x", clones=False)

    code, summary, _, runner = base._cut(root, *flags)

    assert code == 1 and summary["failed_step"] == "first_contact"
    assert summary["recovery"] is None
    assert base.release_metadata.canonical_version(root) == base.CURRENT
    assert not {"first_contact", "pytest", "git commit"} & set(runner.labels)


def test_a_regressing_replay_keeps_the_release_commit_and_both_verdicts(
    tmp_path: Path,
) -> None:
    root = base._with_baselines(base._repo(tmp_path), "py-x")
    regression = "index_cold: files_seen 10 -> 9"
    runner = base.FakeRunner(
        root, {"first_contact": base._replay_result(root, code=1, regressions=[regression])}
    )

    code, summary, _, runner = base._cut(root, "--push", runner=runner)

    assert code == 1 and summary["failed_step"] == "first_contact_replay"
    assert regression in summary["reason"]
    statuses = base._statuses(summary)
    assert {statuses[name] for name in ("receipt", "tag", "store_check", "push")} == {"not_run"}
    assert not {"receipt record", "git tag", "git push"} & set(runner.labels)
    recovery = summary["recovery"]
    assert f"release commit {base.RELEASE_SHA}" in recovery
    # NF-2026-03197: the rerun keeps HEAD as the release commit of VERSION, so nothing is reset.
    assert "nothing to restore" in recovery and "git reset" not in recovery
    record = root / ".scratch" / "release" / base.VERSION / base.release_cut.RESUME_RECORD
    steps = json.loads(record.read_text(encoding="utf-8"))["steps"]
    assert {"host_tests", "wsl_tests"} <= set(steps)


def test_skip_first_contact_and_a_dry_run_cover_the_replay_step(tmp_path: Path) -> None:
    root = base._with_baselines(base._repo(tmp_path / "skipped"), "py-x", clones=False)

    code, summary, _, runner = base._cut(root, "--skip-first-contact")

    assert code == 0, summary["reason"]
    steps = {s["name"]: s for s in summary["steps"]}
    for name in ("first_contact", "first_contact_replay"):
        assert steps[name]["status"] == "skipped"
        assert steps[name]["detail"] == "--skip-first-contact"
    assert "first_contact" not in runner.labels

    planned_root = base._with_baselines(base._repo(tmp_path / "plan"), "py-x")
    code, planned, lines, runner = base._cut(planned_root, "--dry-run")
    assert code == 0, planned["reason"]
    assert base._statuses(planned)["first_contact_replay"] == "planned"
    assert any(line.startswith("plan    first_contact_replay") for line in lines)
    assert "first_contact" not in runner.labels
