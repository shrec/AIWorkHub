"""NF-2026-02662: the accept test-impact lane runs on a sparse worker worktree.

Measured: 28 of 28 accepts fell back to ``file_fallback`` with
``impact_map_candidate_tree_incomplete:<path>``, because ``candidate_root`` is the
worker's sparse worktree. A path the candidate's index marks skip-worktree is
unchanged from its ``HEAD`` and so counts as present; a path the index does not track
at all (ignored build output) is host environment, never candidate content. A tracked
path that is neither a file nor skip-worktree, or an unreadable index, still refuses.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from aiworkhub import accept_neighbour_tests as neighbours
from aiworkhub import card_contract_advice
from aiworkhub import source_graph as sg
from aiworkhub import test_impact_select as tis

pytestmark = pytest.mark.usefixtures("native_git_cwd_or_skip")

MOD = "src/pkg/mod.py"
UTIL = "src/pkg/util.py"  # an unchanged recorded dependency the sparse worktree lacks
TEST_MOD = "tests/test_mod.py"
TEST_SPARSE = "tests/test_sparse.py"
RATCHET = "tests/test_module_size_ratchet.py"
NODE_F = f"{TEST_MOD}::test_f"
NODE_S = f"{TEST_SPARSE}::test_s"
EGG = "src/pkg.egg-info/entry_points.txt"  # ignored build output in the host tree
INDEX_PHASE = "neighbour_impact_candidate_index"
TRACKED = {
    ".gitignore": "*.egg-info/\n.aiworkhub/\n__pycache__/\n",
    "src/pkg/__init__.py": "",
    MOD: "def f():\n    return 1\n",
    UTIL: "U = 1\n",
    TEST_MOD: "from pkg import mod\n\n\ndef test_f():\n    assert mod.f() == 1\n",
    TEST_SPARSE: "def test_s():\n    assert True\n",
    RATCHET: "def test_r():\n    assert True\n",
}


def _git(repo: Path, *args: str) -> str:
    argv = [
        "git", "-c", "user.name=sparse", "-c", "user.email=sparse@example.invalid",
        "-c", "commit.gpgsign=false", "-c", "core.autocrlf=false", *args,
    ]
    return subprocess.run(argv, cwd=repo, check=True, capture_output=True, text=True).stdout


def _populate(tree: Path, files: dict[str, str]) -> None:
    for relative, text in files.items():
        target = tree / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(text.encode("utf-8"))


def _record_map(root: Path, extra: tuple[str, ...] = ()) -> None:
    """A fresh map of ``root``: test_f reads mod.f, test_s and the ratchet read nothing."""
    objects = [f"{MOD}::f", NODE_F, NODE_S, f"{RATCHET}::test_r"]
    rows = {NODE_F: (TEST_MOD, [0, 1]), NODE_S: (TEST_SPARSE, [2]),
            f"{RATCHET}::test_r": (RATCHET, [3])}
    payload = {
        "schema_id": tis.SCHEMA_ID,
        "objects": objects,
        "tests": {
            node: {"file": file, "code": code, "reads": [], "children": [], "incomplete": False}
            for node, (file, code) in rows.items()
        },
        "digests": {
            path: tis.content_digest((root / path).read_bytes())
            for path in (MOD, UTIL, TEST_MOD, TEST_SPARSE, RATCHET, *extra)
        },
        "import_time": [],
        "import_reads": {},
    }
    target = tis.map_directory(root) / tis.MAP_FILE_NAME
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(payload), encoding="utf-8")


@pytest.fixture(autouse=True)
def _structural_graph(monkeypatch: pytest.MonkeyPatch) -> None:
    """A structural lane that answers without a live index, should the lane fall back."""
    monkeypatch.setattr(
        card_contract_advice, "_freshness_states", lambda root, paths: dict.fromkeys(paths, "fresh")
    )
    monkeypatch.setattr(
        sg, "analytics_query",
        lambda *_a, **_k: {"scope": "query_matches", "related_tests": [], "truncated": False},
    )


def _sparsify(candidate: Path, path: str) -> None:
    _git(candidate, "update-index", "--skip-worktree", "--", path)
    (candidate / path).unlink()


def _restore(candidate: Path, path: str) -> None:
    _git(candidate, "update-index", "--no-skip-worktree", "--", path)
    _git(candidate, "checkout", "--", path)


@pytest.fixture
def trees(tmp_path: Path) -> tuple[Path, Path]:
    """The canonical tree (with ignored build output) and a sparse candidate editing ``f``.

    The candidate is its own repository holding the committed files; ``UTIL`` is marked
    skip-worktree and absent on disk, as in a sparse worker worktree.
    """
    root = tmp_path / "canonical"
    _populate(root, {**TRACKED, EGG: "[console_scripts]\n"})
    _record_map(root, extra=(EGG,))
    candidate = tmp_path / "candidate"
    _populate(candidate, TRACKED)
    _git(candidate, "init", "-q", "--template=")
    _git(candidate, "add", "--", *sorted(TRACKED))
    _git(candidate, "commit", "-q", "-m", "fixture")
    _sparsify(candidate, UTIL)
    (candidate / MOD).write_bytes(b"def f():\n    return int('1')\n")
    return root, candidate


@pytest.fixture
def index_calls(monkeypatch: pytest.MonkeyPatch) -> list[list[str]]:
    """Every candidate-index read the lane issues, delegating to the real runner."""
    calls: list[list[str]] = []
    real = neighbours._workspace._run

    def spy(argv: list[str], **kwargs: Any) -> Any:
        if kwargs.get("phase") == INDEX_PHASE:
            calls.append(list(argv))
        return real(argv, **kwargs)

    monkeypatch.setattr(neighbours._workspace, "_run", spy)
    return calls


def _select(root: Path, candidate: Path) -> Any:
    return neighbours.select_neighbour_tests(root, [MOD], [], candidate_root=candidate)


def test_a_skip_worktree_path_no_longer_makes_the_candidate_incomplete(
    trees: tuple[Path, Path], index_calls: list[list[str]]
) -> None:
    root, candidate = trees
    assert "S " + UTIL in _git(candidate, "ls-files", "-t").splitlines()
    selection = _select(root, candidate)
    assert selection.lane == neighbours.LANE_IMPACT_MAP, selection.lane_reason
    assert selection.lane_reason == "impact_map_fresh:1"
    assert selection.tests == (NODE_F, RATCHET)
    # The index is read once per lane run, never per path.
    assert len(index_calls) == 1
    assert index_calls[0][-3:] == ["ls-files", "-t", "-z"]


def test_a_full_candidate_reads_no_index(
    trees: tuple[Path, Path], index_calls: list[list[str]]
) -> None:
    root, candidate = trees
    _restore(candidate, UTIL)
    map_path = tis.map_directory(root) / tis.MAP_FILE_NAME
    payload = json.loads(map_path.read_text(encoding="utf-8"))
    del payload["digests"][EGG]
    map_path.write_text(json.dumps(payload), encoding="utf-8")
    assert _select(root, candidate).lane == neighbours.LANE_IMPACT_MAP
    assert index_calls == []


def test_an_untracked_ignored_root_file_does_not_make_the_candidate_incomplete(
    trees: tuple[Path, Path], index_calls: list[list[str]]
) -> None:
    root, candidate = trees
    _restore(candidate, UTIL)
    assert (root / EGG).is_file() and not (candidate / EGG).exists()
    assert _git(candidate, "ls-files", "--", EGG) == ""
    selection = _select(root, candidate)
    assert selection.lane == neighbours.LANE_IMPACT_MAP, selection.lane_reason
    assert selection.lane_reason == "impact_map_fresh:1"
    assert len(index_calls) == 1


def test_a_tracked_path_neither_present_nor_skip_worktree_is_still_incomplete(
    trees: tuple[Path, Path], index_calls: list[list[str]]
) -> None:
    root, candidate = trees
    (candidate / RATCHET).unlink()  # tracked, deleted, no skip-worktree bit
    selection = _select(root, candidate)
    assert selection.lane == neighbours.LANE_STRUCTURAL
    assert selection.lane_reason == f"impact_map_candidate_tree_incomplete:{RATCHET}"
    assert len(index_calls) == 1


def _failing_index(monkeypatch: pytest.MonkeyPatch, outcome: Any) -> None:
    real = neighbours._workspace._run

    def run(argv: list[str], **kwargs: Any) -> Any:
        if kwargs.get("phase") != INDEX_PHASE:
            return real(argv, **kwargs)
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome

    monkeypatch.setattr(neighbours._workspace, "_run", run)


@pytest.mark.parametrize(
    "outcome",
    [
        OSError("git missing"),
        SimpleNamespace(returncode=128, stdout="", stderr="fatal: not a git repository"),
        SimpleNamespace(returncode=0, stdout="", stderr=""),
        SimpleNamespace(returncode=0, stdout=f"S{UTIL}\x00", stderr=""),
        SimpleNamespace(returncode=0, stdout=f"S src/�.py\x00S {UTIL}\x00", stderr=""),
    ],
    ids=["raises", "nonzero", "empty", "unparsable", "undecodable"],
)
def test_a_git_failure_still_makes_the_candidate_incomplete(
    trees: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch, outcome: Any
) -> None:
    root, candidate = trees
    _failing_index(monkeypatch, outcome)
    selection = _select(root, candidate)
    assert selection.lane == neighbours.LANE_STRUCTURAL
    # Sorted presence order: the ignored egg-info file comes first and is unknown too.
    assert selection.lane_reason == f"impact_map_candidate_tree_incomplete:{EGG}"
    assert neighbours._read_candidate_index(candidate) is None
    # The skip-worktree path alone (no egg-info recorded) still refuses on an unknown index.
    map_path = tis.map_directory(root) / tis.MAP_FILE_NAME
    payload = json.loads(map_path.read_text(encoding="utf-8"))
    del payload["digests"][EGG]
    map_path.write_text(json.dumps(payload), encoding="utf-8")
    assert _select(root, candidate).lane_reason == f"impact_map_candidate_tree_incomplete:{UTIL}"


def test_selected_tests_accept_skip_worktree_but_a_changed_test_must_be_a_file(
    trees: tuple[Path, Path],
) -> None:
    _root, candidate = trees
    _sparsify(candidate, TEST_SPARSE)
    presence = neighbours._CandidatePresence(candidate)
    selected = {NODE_S: ("a",)}
    tests, problem = neighbours._impact_tests(candidate, selected, [], presence=presence)
    assert (tests, problem) == ((NODE_S,), "")
    # Without the index (as before), and when the test is itself a changed path, the
    # absent file is unrunnable.
    assert neighbours._impact_tests(candidate, selected, [])[1] == (
        f"impact_map_unrunnable:{NODE_S}"
    )
    assert neighbours._impact_tests(
        candidate, selected, [], presence=presence, changed=[TEST_SPARSE]
    )[1] == f"impact_map_unrunnable:{NODE_S}"
    # An untracked selected test is not candidate content either: unrunnable.
    gone = {"tests/test_gone.py": ("b",)}
    assert neighbours._impact_tests(candidate, gone, [], presence=presence)[1] == (
        "impact_map_unrunnable:tests/test_gone.py"
    )
