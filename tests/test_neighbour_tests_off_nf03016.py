"""NF-2026-03016: the owner's host switch turns neighbour tests off.

While ``.aiworkhub/config/neighbour_tests.off`` exists nothing is selected or swept and no
sweep hold is reported; the skip is recorded by reason, never as a run.
"""

from __future__ import annotations

from pathlib import Path

from aiworkhub import neighbour_select
from aiworkhub import post_accept_neighbour_sweep as sweep

_CHANGED = ["src/aiworkhub/alpha.py"]


def _touch(root: Path, relative: str, text: str = "") -> None:
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def test_the_switch_empties_the_selection_the_sweep_and_the_hold(tmp_path: Path) -> None:
    _touch(tmp_path, "tests/test_alpha.py")
    hold = sweep.hold_path(tmp_path)
    hold.parent.mkdir(parents=True)
    hold.write_text('{"reason": "red"}', encoding="utf-8")

    before = neighbour_select.select_neighbour_tests(tmp_path, _CHANGED, ())
    assert "tests/test_alpha.py" in before.tests
    assert sweep.hold_state(tmp_path) == {"reason": "red", "held": True}

    _touch(tmp_path, neighbour_select.NEIGHBOUR_TESTS_OFF)

    selection = neighbour_select.select_neighbour_tests(tmp_path, _CHANGED, ())
    assert selection.tests == ()
    assert selection.deferred_tests == ()
    assert selection.reason == neighbour_select.NEIGHBOUR_TESTS_OFF_REASON
    assert sweep.hold_state(tmp_path) is None
    assert sweep.run_sweep(tmp_path, execute=_never) == {
        "ran": False, "reason": neighbour_select.NEIGHBOUR_TESTS_OFF_REASON,
    }
    assert hold.is_file()  # kept: removing the switch restores the hold


def _never(_tests: tuple[str, ...]) -> dict[str, object]:
    raise AssertionError("the sweep ran while neighbour tests are off")
