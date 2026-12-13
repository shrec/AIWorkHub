"""NF-2026-02663: a correction amending a path outside a sparse candidate applies.

Accept validates an ``allowed_writes_amendment`` path the sealed candidate never
changed against canonical bytes. The host stage re-applies the same patch with
the (sparse) candidate worktree as its frame, so the preimage of such a path
comes from the stage tree, which holds the canonical base.
"""

from __future__ import annotations

import pytest

from aiworkhub import host_validation_stage as hvs

NEIGHBOUR = "tests/test_neighbour.py"
RED = b"def test_n():\n    assert 0\n"
GREEN = b"def test_n():\n    assert 1\n"
FIX = (
    f"--- a/{NEIGHBOUR}\n"
    f"+++ b/{NEIGHBOUR}\n"
    "@@ -1,2 +1,2 @@\n"
    " def test_n():\n"
    "-    assert 0\n"
    "+    assert 1\n"
)


def test_amended_path_absent_from_the_candidate_anchors_on_the_stage_tree(tmp_path):
    candidate, tree = tmp_path / "candidate", tmp_path / "tree"
    candidate.mkdir()  # sparse: the neighbour was never checked out
    (tree / "tests").mkdir(parents=True)
    (tree / NEIGHBOUR).write_bytes(RED)

    assert hvs.apply_correction_to_tree(tree, FIX, candidate) == [NEIGHBOUR]
    assert (tree / NEIGHBOUR).read_bytes() == GREEN
    assert not (candidate / "tests").exists()


def test_a_path_missing_from_candidate_and_tree_still_refuses(tmp_path):
    candidate, tree = tmp_path / "candidate", tmp_path / "tree"
    candidate.mkdir()
    tree.mkdir()

    with pytest.raises(hvs.HostStageCorrectionError, match="patch_target_missing"):
        hvs.apply_correction_to_tree(tree, FIX, candidate)
    assert list(tree.iterdir()) == []
