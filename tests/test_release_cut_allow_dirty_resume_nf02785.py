"""NF-2026-02785: an untracked --allow-dirty path no longer voids the WSL resume.

Measured at the 0.13.38 cut: an untracked owner document passed through --allow-dirty
counted as an unmapped changed path, so ``wsl_tests_resume_skipped:impact_map_unmapped:DOC``
and ``wsl_tests_progress_skipped:impact_map_unmapped:DOC`` discarded the previous failed
run's record, and the rerun after a one-test fix ran the whole WSL suite (35 280 nodes,
15 min 53 s). The WSL suite runs on ``git archive HEAD``, which never holds such a path, so a
resume or carry from a recorded commit no longer asks the map about an --allow-dirty path
HEAD does not hold. A path HEAD does hold, dirty or not, is checked as before.

These tests drive scripts/release_cut.py through the fake runner and injected selector of
tests/test_release_cut_incremental_nf00976.py, which owns them: no pytest, WSL or git runs.
The fake runner answers ``git ls-tree HEAD`` with what HEAD holds.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from test_release_cut_incremental_nf00976 import (  # noqa: F401  (_no_git is an autouse fixture)
    IMPACT_NODE,
    INVARIANT_TESTS,
    NORMAL,
    RELEASE_SHA,
    WSL_FAILURE,
    WSL_NODE,
    FakeRunner,
    Selector,
    _after_basetemp,
    _cut,
    _full_then_alone,
    _guarded,
    _no_git,
    _release_files,
    _repo,
    _selection,
    _write,
    release_cut,
    IMPACT_BASE,
    FULL_REASON,
    IMPACT_MODULE,
    Completed,
)

# The untracked owner document of the 0.13.38 cut, passed through --allow-dirty.
DOC = "docs/NEIGHBOUR_TESTS_REFACTOR_PLAN.md"
FULL = ["tests"]


def _rerun_after_failed_wsl_cut(
    tmp_path: Path, *, head_holds_doc: bool
) -> tuple[int, dict[str, Any], FakeRunner]:
    """Fail the WSL suite of one cut, then rerun with DOC dirty under --allow-dirty.

    The rerun's selector names DOC and one mapped module as changed since the recorded
    commit; no test names DOC. ``git ls-tree HEAD`` answers DOC when HEAD holds it. DOC is
    dirty with the same bytes in both cuts, so the host entry of an untracked DOC matches
    (NF-2026-03138).
    """

    root = _repo(tmp_path)
    _write(root / DOC, "# plan\n")
    responses = {
        "git status": Completed(0, f"?? {DOC}\0"),
        "git ls-tree": Completed(0, f"{DOC}\0" if head_holds_doc else ""),
    }
    runner = FakeRunner(
        root, {**responses, "wsl pytest": _full_then_alone(WSL_FAILURE, WSL_FAILURE)}
    )
    selector = Selector({IMPACT_BASE: _selection(full=FULL_REASON)})
    code, summary = _cut(root, "--allow-dirty", "docs", runner=runner, selector=selector)
    assert code == 1 and summary["failed_step"] == "wsl_tests", summary["reason"]
    _release_files(root)  # the recovery line's reset and checkout
    runner = FakeRunner(root, responses)
    selector = Selector(
        {
            IMPACT_BASE: _selection(full=FULL_REASON),
            RELEASE_SHA: _selection(changed=(IMPACT_MODULE, DOC)),
        }
    )
    code, summary = _cut(root, "--allow-dirty", "docs", runner=runner, selector=selector)
    return code, summary, runner


def test_an_untracked_allow_dirty_path_keeps_the_wsl_resume(tmp_path: Path) -> None:
    code, summary, runner = _rerun_after_failed_wsl_cut(tmp_path, head_holds_doc=False)

    assert code == 0, summary["reason"]
    resumed = _after_basetemp(_guarded(runner.argv_of("wsl pytest")[0])[1])
    assert resumed == sorted(["tests/test_posix_modes.py", IMPACT_NODE, *INVARIANT_TESTS])
    assert resumed != FULL
    selection = summary["test_selection"]
    assert selection["lane"] == release_cut.LANE_RESUME != release_cut.LANE_FULL_SUITE
    reason = selection["fallback_reason"]
    assert f"wsl_tests_resumed:since:{RELEASE_SHA[:12]}:failed:1" in reason
    assert "impact_map_unmapped" not in reason
    assert "_skipped" not in reason


def test_a_tracked_unmapped_allow_dirty_path_still_runs_the_whole_wsl_suite(
    tmp_path: Path,
) -> None:
    code, summary, runner = _rerun_after_failed_wsl_cut(tmp_path, head_holds_doc=True)

    assert code == 0, summary["reason"]
    assert _after_basetemp(_guarded(runner.argv_of("wsl pytest")[0])[1]) == FULL
    reason = summary["test_selection"]["fallback_reason"]
    assert reason.startswith(NORMAL)
    assert f"wsl_tests_resume_skipped:impact_map_unmapped:{DOC}" in reason
    assert summary["test_selection"]["lane"] == release_cut.LANE_FULL_SUITE
