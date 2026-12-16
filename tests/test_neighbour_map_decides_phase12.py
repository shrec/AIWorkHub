"""Neighbour refactor Phase 1.2: a fresh impact map that decides for every changed
path already holds each recorded test node that executed the change, so the reach and
direct scans are skipped and named; a path the map lacks keeps both tiers."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from aiworkhub import accept_neighbour_tests as neighbours

MOD = "src/pkg/widget.py"


def _run(
    root: Path, monkeypatch: pytest.MonkeyPatch, lane_reason: str
) -> tuple[neighbours.NeighbourSelection, list[str]]:
    calls: list[str] = []

    def impact(*args: Any, **_kwargs: Any) -> Any:
        return neighbours.NeighbourSelection(
            tests=("tests/test_a.py",), reason="", limit=args[3],
            lane=neighbours.LANE_IMPACT_MAP, lane_reason=lane_reason,
        ), ""

    def reach(_root: Any, selection: Any, *_args: Any, **_kwargs: Any) -> Any:
        calls.append("reach")
        return selection

    def direct(*_args: Any, **_kwargs: Any) -> Any:
        calls.append("direct")
        return (), (), ""

    def names(*_args: Any, **_kwargs: Any) -> Any:
        calls.append("names")
        return None

    monkeypatch.setattr(neighbours, "_impact_lane", impact)
    monkeypatch.setattr(neighbours, "_with_reach", reach)
    monkeypatch.setattr(neighbours, "_direct_importers", direct)
    monkeypatch.setattr(neighbours, "_changed_names", names)
    selection = neighbours.select_neighbour_tests(root, [MOD], [], candidate_root=root)
    return selection, calls


def test_a_map_deciding_for_every_path_skips_reach_and_direct(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    selection, calls = _run(tmp_path, monkeypatch, "impact_map_fresh:1")
    assert calls == []
    assert selection.lane == neighbours.LANE_IMPACT_MAP
    assert selection.reach_reason == neighbours.MAP_DECIDES_REASON
    assert selection.direct_reason == neighbours.MAP_DECIDES_REASON


def test_a_path_the_map_lacks_keeps_both_tiers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    reason = f"impact_map_fresh:1{neighbours._UNMAPPED_MARK}1:impact_map_unrecorded:src/x.py:0"
    selection, calls = _run(tmp_path, monkeypatch, reason)
    assert calls == ["names", "reach", "direct"]
    assert selection.reach_reason != neighbours.MAP_DECIDES_REASON
