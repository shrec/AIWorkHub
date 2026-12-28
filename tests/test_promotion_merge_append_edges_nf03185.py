"""Two appends merge without a final newline or beside a marker-like line (NF-2026-03185)."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

_SRC = Path(__file__).resolve().parents[1] / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))
from aiworkhub import promotion_merge  # noqa: E402


def _merge(tmp_path: Path, base: bytes, canonical: bytes, candidate: bytes) -> bytes | None:
    """Run the helper on plain files; the inputs and the merge home stay untouched."""

    files, home = tmp_path / "files", tmp_path / "home"
    files.mkdir()
    home.mkdir()
    ours, theirs = files / "ours", files / "theirs"
    ours.write_bytes(canonical)
    theirs.write_bytes(candidate)
    merged = promotion_merge._merge_concurrent_inserts(home, ours, base, theirs)
    assert ours.read_bytes() == canonical
    assert theirs.read_bytes() == candidate
    assert sorted(files.iterdir()) == [ours, theirs]
    assert list(home.iterdir()) == [], "no temporary file may stay in the merge home"
    return merged


@pytest.mark.parametrize(
    ("base", "canonical", "candidate", "expected"),
    [
        pytest.param(
            b"one\ntwo",
            b"one\ntwo\nA",
            b"one\ntwo\nB",
            b"one\ntwo\nA\nB\n",
            id="no-final-newline-anywhere",
        ),
        pytest.param(
            b"one\ntwo",
            b"one\ntwo\nA\n",
            b"one\ntwo\nB",
            b"one\ntwo\nA\nB\n",
            id="no-final-newline-on-base-and-candidate",
        ),
        pytest.param(
            b"one",
            b"one\nA",
            b"one\nB",
            b"one\nA\nB\n",
            id="single-line-base",
        ),
        pytest.param(
            b"one\r\ntwo",
            b"one\r\ntwo\r\nA",
            b"one\r\ntwo\r\nB",
            b"one\r\ntwo\r\nA\r\nB\r\n",
            id="crlf",
        ),
        pytest.param(
            b"one\r\ntwo\r\n",
            b"one\r\ntwo\r\nA\r\n",
            b"one\r\ntwo\r\nB\r\n",
            b"one\r\ntwo\r\nA\r\nB\r\n",
            id="crlf-with-final-newline",
        ),
        pytest.param(
            b"Title\n=======\nbody\n",
            b"Title\n=======\nbody\nA\n",
            b"Title\n=======\nbody\nB\n",
            b"Title\n=======\nbody\nA\nB\n",
            id="heading-underline",
        ),
        pytest.param(
            b"Title\n=======\nbody",
            b"Title\n=======\nbody\nA",
            b"Title\n=======\nbody\nB",
            b"Title\n=======\nbody\nA\nB\n",
            id="heading-underline-without-final-newline",
        ),
        pytest.param(
            b"T\n=======\nU\n========\nbody\n",
            b"T\n=======\nU\n========\nbody\nA\n",
            b"T\n=======\nU\n========\nbody\nB\n",
            b"T\n=======\nU\n========\nbody\nA\nB\n",
            id="two-underline-lengths",
        ),
        pytest.param(
            b"T\n=======\n",
            b"T\n=======\nA\n=======\n",
            b"T\n=======\nB\n=======\n",
            b"T\n=======\nA\n=======\nB\n=======\n",
            id="underline-in-both-appends",
        ),
        pytest.param(
            b"x\n<<<<<<< a\n||||||| b\n>>>>>>> c\n",
            b"x\n<<<<<<< a\n||||||| b\n>>>>>>> c\nA\n",
            b"x\n<<<<<<< a\n||||||| b\n>>>>>>> c\nB\n",
            b"x\n<<<<<<< a\n||||||| b\n>>>>>>> c\nA\nB\n",
            id="the-other-three-marker-characters",
        ),
        # NF-2026-03297: one side only appended, the other edited the last line.
        pytest.param(
            b"one\nlast", b"one\nlastA", b"one\nlast\nB", b"one\nlastA\nB\n", id="edit-then-append"
        ),
        pytest.param(
            b"one\nlast", b"one\nlast\nA", b"one\nlastB", b"one\nlastB\nA\n", id="append-then-edit"
        ),
        pytest.param(
            b"T\n=======\n", b"T\n=======\nA\n", b"T\nB\n", b"T\nB\nA\n", id="underline-edit"
        ),
    ],
)
def test_two_appends_merge(tmp_path, native_git_cwd_or_skip, base, canonical, candidate, expected):
    assert _merge(tmp_path, base, canonical, candidate) == expected


@pytest.mark.parametrize(
    ("base", "canonical", "candidate"),
    [
        pytest.param(b"one\nlast", b"one\nlastA", b"one\nlastB", id="same-last-line-no-newline"),
        pytest.param(b"one\nlast\n", b"one\nlastA\n", b"one\nlastB\n", id="same-last-line-newline"),
        pytest.param(b"one\nlast", b"one\nlastA\n", b"one\nlastB", id="same-last-line-mixed"),
    ],
)
def test_two_edits_of_one_line_still_refuse(
    tmp_path, native_git_cwd_or_skip, base, canonical, candidate
):
    assert _merge(tmp_path, base, canonical, candidate) is None


@pytest.mark.parametrize(
    ("inputs", "expected"),
    [
        ((b"", b"plain\n"), 7),
        ((b"=======\n",), 8),
        ((b"x\n=======\n", b"<<<<<<< y\n"), 8),
        ((b"=======\n", b"========\n", b"|||||||\n"), 9),
        ((b"a=======\n", b"x ========\n"), 7),
        ((b"==================================================\n",), 7),
    ],
)
def test_free_marker_size_avoids_every_run_length_in_use(inputs, expected):
    assert promotion_merge._free_marker_size(inputs) == expected


def test_resolve_conflicts_follows_the_marker_size():
    block = b"<" * 9 + b" canonical\na\n" + b"|" * 9 + b" base\n" + b"=" * 9 + b"\nb\n"
    block += b">" * 9 + b" candidate\n"
    assert promotion_merge._resolve_conflicts(block, 9) == (b"a\nb\n", 1)
    # A seven-character underline inside a size-9 block is plain content.
    underlined = block.replace(b"\nb\n", b"\n=======\n")
    assert promotion_merge._resolve_conflicts(underlined, 9) == (b"a\n=======\n", 1)
    assert promotion_merge._resolve_conflicts(block) is None
