"""NF-2026-02482: vendored paths rank behind first-party paths of equal score.

A project-specific focus query returned a vendored Boost copy above the
project's own sources.  Vendored paths (``.gitattributes`` ``linguist-vendored``,
``.gitmodules`` submodule paths, or a conventional directory such as ``boost/``
or ``vendor/``) are now only a tie-breaker: they sort after a first-party hit of
equal score, are never dropped, and never outrank a strictly stronger match.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

_SRC = Path(__file__).resolve().parents[1] / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from aiworkhub import source_graph as sg  # noqa: E402
from aiworkhub import source_graph_vendored as sgv  # noqa: E402
from aiworkhub.repository_state import bootstrap_repository  # noqa: E402

_BODY = "def {name}(x):\n    return x\n"

# (symbol, vendored path, first-party path).  The vendored side of every pair
# sorts BEFORE ``src/`` by file_path, so the pre-existing alphabetical
# tie-break would put it first and only a real vendored penalty can reorder it.
_SAME_SCORE = [
    ("alpha_score", "vendor/lib.py", "src/game.py"),
    ("beta_score", "boost/lib.py", "src/beta_game.py"),
    ("gamma_score", "deps/lib.py", "src/gamma_game.py"),
    ("delta_score", "external/lib.py", "src/delta_game.py"),
    ("eps_score", "aaa/lib.py", "src/eps_game.py"),
    ("zeta_score", "abc/sub/lib.py", "src/zeta_game.py"),
]


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


@pytest.fixture(scope="module")
def repo(tmp_path_factory) -> Path:
    root = tmp_path_factory.mktemp("vendored_rank") / "repo"
    root.mkdir()
    bootstrap_repository(root, repo_name="vendored_rank")
    _write(root / ".gitattributes", "aaa/** linguist-vendored\n*.txt text\n")
    _write(root / ".gitmodules", '[submodule "sub"]\n\tpath = abc/sub\n\turl = x\n')
    for name, vendored, first_party in _SAME_SCORE:
        _write(root / vendored, _BODY.format(name=name))
        _write(root / first_party, _BODY.format(name=name))
    # A vendored exact-name match vs a first-party prefix-only match: a full
    # ranking tier apart, so the vendored hit is strictly the stronger one.
    _write(root / "vendor/strict.py", _BODY.format(name="strict_exact"))
    _write(root / "src/strict_extra.py", _BODY.format(name="strict_exact_extra"))
    sg.build_index(root, incremental=False)
    return root


def _files(repo: Path, query: str) -> list[str]:
    rows = sg.focus(repo, query, budget=16)["matches"]
    seen: list[str] = []
    for row in rows:
        if row["file_path"] not in seen:
            seen.append(row["file_path"])
    return seen


@pytest.mark.parametrize(("name", "vendored", "first_party"), _SAME_SCORE)
def test_same_score_vendored_hit_ranks_after_first_party(repo, name, vendored, first_party):
    files = _files(repo, name)
    assert vendored in files, f"vendored hit was dropped: {files}"
    assert first_party in files
    assert files.index(first_party) < files.index(vendored), files


def test_strictly_stronger_vendored_hit_still_outranks_weaker_first_party(repo):
    files = _files(repo, "strict_exact")
    assert "vendor/strict.py" in files and "src/strict_extra.py" in files
    assert files.index("vendor/strict.py") < files.index("src/strict_extra.py"), files


def test_gitattributes_linguist_vendored_path_is_vendored(tmp_path):
    _write(tmp_path / ".gitattributes", "ext/** linguist-vendored\n")
    paths = sgv.vendored_paths(tmp_path)
    assert paths.is_vendored("ext/x.c")
    assert paths.is_vendored("ext/deep/nested/x.c")
    assert not paths.is_vendored("src/x.c")
    assert not paths.is_vendored("extra/x.c")


def test_gitattributes_negation_and_unrelated_attributes(tmp_path):
    _write(
        tmp_path / ".gitattributes",
        "ext/** linguist-vendored\n"
        "ext/keep/** -linguist-vendored\n"
        "*.txt text\n"
        "docs/** linguist-vendored=false\n",
    )
    paths = sgv.vendored_paths(tmp_path)
    assert paths.is_vendored("ext/a.c")
    assert not paths.is_vendored("ext/keep/a.c")
    assert not paths.is_vendored("notes.txt")
    assert not paths.is_vendored("docs/a.md")


def test_gitmodules_submodule_path_is_vendored(tmp_path):
    _write(
        tmp_path / ".gitmodules",
        '[submodule "libfoo"]\n\tpath = libs/foo\n\turl = https://example.invalid/foo.git\n'
        '[submodule "bar"]\n    path=tools/bar\n',
    )
    paths = sgv.vendored_paths(tmp_path)
    assert paths.is_vendored("libs/foo/src/a.c")
    assert paths.is_vendored("libs/foo")
    assert paths.is_vendored("tools/bar/x.c")
    assert not paths.is_vendored("libs/foobar/a.c")
    assert not paths.is_vendored("libs/a.c")


@pytest.mark.parametrize(
    "segment", ["boost", "third_party", "thirdparty", "vendor", "external", "extern", "deps"],
)
def test_conventional_directory_segments_are_vendored(tmp_path, segment):
    paths = sgv.vendored_paths(tmp_path)
    assert paths.is_vendored(f"{segment}/x.h")
    assert paths.is_vendored(f"src/{segment.upper()}/x.h")
    assert paths.is_vendored(f"a\\{segment}\\x.h")
    assert not paths.is_vendored("src/game.cpp")
    assert not paths.is_vendored(f"src/{segment}.cpp")


def test_classification_is_cached_per_repo_and_invalidated_on_change(tmp_path):
    first = sgv.vendored_paths(tmp_path)
    assert sgv.vendored_paths(tmp_path) is first
    assert not first.is_vendored("lib/x.c")
    _write(tmp_path / ".gitattributes", "lib/** linguist-vendored\n")
    second = sgv.vendored_paths(tmp_path)
    assert second is not first
    assert second.is_vendored("lib/x.c")
