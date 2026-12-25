"""Concurrent inserts at one point promote as both sides (NF-2026-02838)."""

from __future__ import annotations

import hashlib
import subprocess
import sys
from dataclasses import replace
from pathlib import Path

import pytest

_SRC = Path(__file__).resolve().parents[1] / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))
from aiworkhub import promotion_merge  # noqa: E402
from aiworkhub import worker_workspace as ww  # noqa: E402

LEDGER = "ledger.txt"
CARD = {"allowed_writes": [LEDGER]}
BASE = b"one\ntwo\nthree\nfour\nfive\nsix\nseven\neight\n"
CONFLICT = r"^promotion_merge_conflict:ledger\.txt:conflicts=\d+"


def _git(repo: Path, *argv: str) -> None:
    subprocess.run(["git", *argv], cwd=repo, check=True, capture_output=True)


@pytest.fixture
def drift(monkeypatch, tmp_path: Path):
    """Return ``drift(base, first, second) -> (repo, second workspace)``.

    Both candidates start from ``base``; the first is already promoted.
    """

    monkeypatch.setattr(ww, "configured_worktree_root", lambda r: tmp_path / "worktrees")
    monkeypatch.setattr(ww, "chmod_path", lambda path, mode: None)
    monkeypatch.setattr(ww, "_refuse_if_promotion_in_flight", lambda r: None)
    monkeypatch.setattr(
        ww,
        "_credential_home",
        lambda home, adapter, r: home.mkdir(parents=True, exist_ok=True),
    )
    monkeypatch.setattr(ww, "provision_isolated_task_queue_db", lambda r, home: None)
    monkeypatch.setattr(ww, "seal_worker_contract_packet", lambda workspace, card: None)

    def build(base: bytes, first: bytes, second: bytes):
        repo = tmp_path / "repo"
        repo.mkdir()
        _git(repo, "init", "-q")
        _git(repo, "config", "user.email", "test@example.com")
        _git(repo, "config", "user.name", "Test")
        (repo / LEDGER).write_bytes(base)
        _git(repo, "add", LEDGER)
        _git(repo, "commit", "-qm", "base")
        ws_a = ww.create_workspace(repo, "nf2838A", CARD, "test")
        ws_b = ww.create_workspace(repo, "nf2838B", CARD, "test")
        (ws_a.path / LEDGER).write_bytes(first)
        (ws_b.path / LEDGER).write_bytes(second)
        assert promotion_merge.promote_merged(ws_a, [LEDGER]) == [LEDGER]
        assert (repo / LEDGER).read_bytes() == first
        return repo, ws_b

    return build


def _assert_conflict_keeps_canonical(repo: Path, workspace, canonical: bytes) -> None:
    with pytest.raises(ww.WorkspaceError, match=CONFLICT):
        promotion_merge.promote_merged(workspace, [LEDGER])
    assert (repo / LEDGER).read_bytes() == canonical


@pytest.mark.parametrize(
    ("first", "second"),
    [
        pytest.param(b"from A\n", b"from B\n", id="distinct"),
        # Lines both records share must survive in each of them.
        pytest.param(b"\nA {\n  x\n}\n", b"\nB {\n  y\n}\n", id="shared-lines"),
    ],
)
def test_two_appends_keep_base_then_first_then_second(drift, first, second):
    repo, ws_b = drift(BASE, BASE + first, BASE + second)

    assert promotion_merge.promote_merged(ws_b, [LEDGER]) == [LEDGER]
    assert (repo / LEDGER).read_bytes() == BASE + first + second


def test_crlf_appends_keep_both_sides_and_their_line_endings(drift):
    base = BASE.replace(b"\n", b"\r\n")
    repo, ws_b = drift(base, base + b"from A\r\n", base + b"from B\r\n")

    promotion_merge.promote_merged(ws_b, [LEDGER])
    assert (repo / LEDGER).read_bytes() == base + b"from A\r\nfrom B\r\n"


def test_inserts_at_two_shared_points_merge_beside_a_disjoint_edit(drift):
    first = BASE.replace(b"two\n", b"two\nA1\n") + b"A2\n"
    second = BASE.replace(b"two\n", b"two\nB1\n").replace(b"five\n", b"FIVE\n") + b"B2\n"
    repo, ws_b = drift(BASE, first, second)

    promotion_merge.promote_merged(ws_b, [LEDGER])
    assert (repo / LEDGER).read_bytes() == (
        b"one\ntwo\nA1\nB1\nthree\nfour\nFIVE\nsix\nseven\neight\nA2\nB2\n"
    )


def test_combined_tree_validates_the_bytes_that_are_promoted(drift):
    repo, ws_b = drift(BASE, BASE + b"from A\n", BASE + b"from B\n")
    expected = BASE + b"from A\nfrom B\n"

    combined, report = ww.create_combined_validation_workspace(ws_b, CARD, [LEDGER])
    try:
        assert (combined.path / LEDGER).read_bytes() == expected
        assert report["merged_paths"] == {LEDGER: hashlib.sha256(expected).hexdigest()}
    finally:
        ww.cleanup_workspace(repo, combined.path, combined.home)
    promotion_merge.promote_merged(ws_b, [LEDGER], merged_hashes=report["merged_paths"])
    assert (repo / LEDGER).read_bytes() == expected


@pytest.mark.parametrize(
    ("base", "first", "second"),
    [
        pytest.param(
            BASE,
            BASE.replace(b"four\n", b"four A\n"),
            BASE.replace(b"four\n", b"four B\n"),
            id="same-line-edited",
        ),
        pytest.param(
            BASE,
            BASE + b"from A\n",
            BASE.replace(b"eight\n", b"EIGHT\nfrom B\n"),
            id="insert-and-edit-in-one-block",
        ),
        pytest.param(
            BASE,
            BASE.replace(b"two\n", b"two A\n") + b"from A\n",
            BASE.replace(b"two\n", b"two B\n") + b"from B\n",
            id="insert-block-beside-an-edit-block",
        ),
        pytest.param(
            BASE,
            BASE + b"from A\n",
            BASE.replace(b"eight\n", b"from B\n"),
            id="insert-against-a-deleted-line",
        ),
        pytest.param(
            b'[\n  "base"\n]\n',
            b'[\n  "base",\n  "A"\n]\n',
            b'[\n  "base",\n  "B"\n]\n',
            id="json-trailing-comma",
        ),
        # Marker-looking lines in an input merge since NF-2026-03185; see
        # test_appends_with_edge_cases_keep_both_sides below.
    ],
)
def test_anything_but_pure_inserts_still_refuses(drift, base, first, second):
    repo, ws_b = drift(base, first, second)

    _assert_conflict_keeps_canonical(repo, ws_b, first)


@pytest.mark.parametrize("failing_union", [False, True], ids=["diff3-run", "union-run"])
def test_git_failure_after_the_conflict_keeps_the_refusal(drift, monkeypatch, failing_union):
    repo, ws_b = drift(BASE, BASE + b"from A\n", BASE + b"from B\n")
    real = promotion_merge._merge_file

    def failing(*args, union=False, diff3=False, **kwargs):
        if diff3 and union == failing_union:
            return None, b""
        return real(*args, union=union, diff3=diff3, **kwargs)

    monkeypatch.setattr(promotion_merge, "_merge_file", failing)
    _assert_conflict_keeps_canonical(repo, ws_b, BASE + b"from A\n")


def test_missing_base_blob_refuses_even_for_two_appends(drift):
    repo, ws_b = drift(BASE, BASE + b"from A\n", BASE + b"from B\n")

    with pytest.raises(ww.WorkspaceError, match=r"^parent_changed_since_launch:ledger\.txt"):
        promotion_merge.promote_merged(replace(ws_b, parent_baseline_blob={}), [LEDGER])
    assert (repo / LEDGER).read_bytes() == BASE + b"from A\n"


@pytest.mark.parametrize(
    ("canonical", "candidate", "expected"),
    [
        (BASE + b"A\n", BASE + b"B\n", BASE + b"A\nB\n"),
        (
            BASE + b"\nA {\n  x\n}\n",
            BASE + b"\nB {\n  y\n}\n",
            BASE + b"\nA {\n  x\n}\n\nB {\n  y\n}\n",
        ),
        (BASE.replace(b"four", b"four A"), BASE.replace(b"four", b"four B"), None),
        (BASE + b"A\n", BASE.replace(b"eight\n", b"EIGHT\nB\n"), None),
        # NF-2026-03185: a ======= line no longer blocks the merge.
        (BASE + b"=======\nA\n", BASE + b"B\n", BASE + b"=======\nA\nB\n"),
    ],
    ids=["distinct", "shared-lines", "same-line", "insert-and-edit", "marker-line"],
)
def test_real_git_merge_of_plain_files(
    tmp_path, native_git_cwd_or_skip, canonical, candidate, expected
):
    # Real git on plain files: pins the --diff3/--union output the helper
    # relies on without a repository or workspace around it.
    ours, theirs = tmp_path / "ours", tmp_path / "theirs"
    ours.write_bytes(canonical)
    theirs.write_bytes(candidate)
    conflicts, _ = promotion_merge._merge_file(tmp_path, ours, BASE, theirs)
    assert conflicts, "the plain merge must report a conflict first"

    merged = promotion_merge._merge_concurrent_inserts(tmp_path, ours, BASE, theirs)
    assert merged == expected
    assert ours.read_bytes() == canonical


_BLOCK = b"<<<<<<< canonical\na\n||||||| base\n=======\nb\n>>>>>>> candidate\n"


@pytest.mark.parametrize(
    ("output", "expected"),
    [
        (_BLOCK, 1),
        (b"x\n" + _BLOCK + b"y\n" + _BLOCK, 2),
        (_BLOCK.replace(b"\n", b"\r\n"), 1),
        (b"", None),
        (b"no blocks\n", None),
        (_BLOCK.replace(b"base\n", b"base\nold\n"), None),
        (_BLOCK.replace(b"base\n", b"base\n\n"), None),
        (_BLOCK.replace(b"||||||| base\n", b""), None),
        (_BLOCK.replace(b">>>>>>> candidate\n", b""), None),
        (_BLOCK + b"=======\n", None),
        (_BLOCK.replace(b"candidate", b"other"), None),
    ],
)
def test_only_balanced_blocks_with_empty_base_count(output, expected):
    assert promotion_merge._insert_only_conflicts(output) == expected


# NF-2026-03185: appends without a final newline or beside marker-like lines.
_NO_NL = b"one\ntwo"
_CRLF_NO_NL = b"one\r\ntwo"


@pytest.mark.parametrize(
    ("base", "first", "second", "expected"),
    [
        pytest.param(
            _NO_NL, _NO_NL + b"\nA", _NO_NL + b"\nB", _NO_NL + b"\nA\nB\n", id="no-final-newline"
        ),
        pytest.param(
            _CRLF_NO_NL,
            _CRLF_NO_NL + b"\r\nA",
            _CRLF_NO_NL + b"\r\nB",
            _CRLF_NO_NL + b"\r\nA\r\nB\r\n",
            id="crlf-no-final-newline",
        ),
        pytest.param(
            b"T\n=======\nbody\n",
            b"T\n=======\nbody\nA\n",
            b"T\n=======\nbody\nB\n",
            b"T\n=======\nbody\nA\nB\n",
            id="heading-underline",
        ),
        pytest.param(
            BASE,
            BASE + b"<<<<<<< canonical\nfrom A\n",
            BASE + b"from B\n",
            BASE + b"<<<<<<< canonical\nfrom A\nfrom B\n",
            id="marker-line-in-canonical",
        ),
        pytest.param(
            BASE,
            BASE + b"from A\n",
            BASE + b"from B\n>>>>>>> candidate\n",
            BASE + b"from A\nfrom B\n>>>>>>> candidate\n",
            id="marker-line-in-candidate",
        ),
        pytest.param(
            BASE,
            BASE + b"||||||| base\nfrom A\n",
            BASE + b"=======\nfrom B\n",
            BASE + b"||||||| base\nfrom A\n=======\nfrom B\n",
            id="other-marker-characters",
        ),
    ],
)
def test_appends_with_edge_cases_keep_both_sides(drift, base, first, second, expected):
    repo, ws_b = drift(base, first, second)

    assert promotion_merge.promote_merged(ws_b, [LEDGER]) == [LEDGER]
    assert (repo / LEDGER).read_bytes() == expected


@pytest.mark.parametrize(
    ("base", "first", "second"),
    [
        pytest.param(_NO_NL, _NO_NL + b"A", _NO_NL + b"B", id="same-last-line-no-newline"),
        pytest.param(b"one\ntwo\n", b"one\ntwoA\n", b"one\ntwoB\n", id="same-last-line-newline"),
        pytest.param(_NO_NL, _NO_NL + b"A", _NO_NL + b"\nB", id="edit-then-append-no-newline"),
        pytest.param(b"one\ntwo\n", b"one\ntwoA\n", b"one\ntwo\nB\n", id="edit-then-append"),
        pytest.param(_NO_NL, _NO_NL + b"\nA", _NO_NL + b"B", id="append-then-edit-no-newline"),
    ],
)
def test_last_line_edits_still_refuse(drift, base, first, second):
    repo, ws_b = drift(base, first, second)

    _assert_conflict_keeps_canonical(repo, ws_b, first)


def test_planning_leaves_files_and_merge_home_untouched(drift):
    repo, ws_b = drift(_NO_NL, _NO_NL + b"\nA", _NO_NL + b"\nB")

    def snapshot():
        return (
            (repo / LEDGER).read_bytes(),
            (ws_b.path / LEDGER).read_bytes(),
            sorted(path.name for path in ws_b.home.iterdir()),
        )

    before = snapshot()
    assert promotion_merge.plan_merges(ws_b, [LEDGER]) == {LEDGER: _NO_NL + b"\nA\nB\n"}
    assert snapshot() == before
