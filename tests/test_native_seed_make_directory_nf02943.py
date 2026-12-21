"""NF-2026-02943: ``make -C DIR`` seeds DIR, never the repository root.

A card whose validation row is ``make -C native/x check`` was refused at
launch with ``seed_file_limit_exceeded`` because the native seed chose ``.``
as the build root.  The directory named by ``-C`` / ``--directory`` is now the
root (plus the tracked files its Makefile includes); a row without one keeps
the whole tracked tree.
"""

from __future__ import annotations

from collections.abc import Iterable
from pathlib import Path

import pytest

from aiworkhub import worker_workspace
from aiworkhub.worker_workspace_native_seed import (
    native_build_roots,
    native_build_support,
)

_FILES = {
    "README.md": "root\n",
    "docs/guide.md": "guide\n",
    "other/other.c": "int other;\n",
    "native/x/Makefile": "include ../common/rules.mk\ncheck:\n\t$(CC) main.c\n",
    "native/x/main.c": "int main(void) { return 0; }\n",
    "native/x/sub/helper.c": "int helper;\n",
    "native/common/rules.mk": "include ../shared/vars.mk\nCC=cc\n",
    "native/shared/vars.mk": "FLAGS=-O2\n",
    "native/unrelated/leak.c": "int leak;\n",
}


@pytest.fixture()
def repo(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    listed: list[tuple[str, ...]],
) -> Path:
    """A tree on disk whose tracked set is exactly ``_FILES``.

    The git index is replaced by a lister with ``git ls-files -- <pathspec>``
    semantics (``.`` is everything, a directory lists recursively, anything
    else matches exactly), so the test needs no git executable.
    """
    root = tmp_path / "repo"
    for relative, text in _FILES.items():
        path = root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    # Present on disk but untracked: must never be seeded.
    (root / "native" / "x" / "build.log").write_text("private\n", encoding="utf-8")

    def _tracked(_repo: Path, candidates: Iterable[str]) -> set[str]:
        entries = tuple(candidates)
        listed.append(entries)
        return {
            relative
            for relative in _FILES
            for entry in entries
            if entry == "." or relative == entry or relative.startswith(entry + "/")
        }

    monkeypatch.setattr(worker_workspace, "_tracked_repository_paths", _tracked)
    return root


@pytest.fixture()
def listed() -> list[tuple[str, ...]]:
    """Every entry tuple the native seed asked the tracked-path lister for."""
    return []


_X_TREE = (
    "native/x/Makefile",
    "native/x/main.c",
    "native/x/sub/helper.c",
)
_X_INCLUDES = ("native/common/rules.mk", "native/shared/vars.mk")


@pytest.mark.parametrize(
    "row",
    [
        "make -C native/x check",
        "make --directory=native/x check",
        "make --directory native/x check",
        "make -Cnative/x check",
        "make -j4 check -C native/x",
        "make -C native/x/ check",
        "make -C native -C x check",
        "cd native && make -C x check",
    ],
)
def test_make_directory_seeds_that_directory_and_its_includes(
    repo: Path, listed: list[tuple[str, ...]], row: str
) -> None:
    seeded = native_build_support(repo, [row])

    assert seeded == tuple(sorted((*_X_TREE, *_X_INCLUDES)))
    assert listed and all("." not in entries for entries in listed)
    for relative in ("README.md", "docs/guide.md", "native/unrelated/leak.c"):
        assert relative not in seeded
    assert "native/x/build.log" not in seeded


def test_make_directory_roots_are_never_the_repository_root() -> None:
    assert native_build_roots(["make -C native/x check"]) == ("native/x",)
    assert native_build_roots(["make --directory=native/x check"]) == ("native/x",)
    assert native_build_roots(["make --directory native/x check"]) == ("native/x",)
    assert native_build_roots(["make -C a check", "make -C b check"]) == ("a", "b")


def test_make_without_directory_keeps_whole_tree(
    repo: Path, listed: list[tuple[str, ...]]
) -> None:
    seeded = native_build_support(repo, ["make check"])

    assert listed == [(".",)]
    assert set(seeded) == set(_FILES)
    assert "native/x/build.log" not in seeded
    assert native_build_roots(["make check"]) == (".",)


def test_non_make_driver_keeps_whole_tree_and_widens_a_make_directory_row(
    repo: Path,
) -> None:
    assert native_build_roots(["cmake -S native/x -B build"]) == (".",)
    assert native_build_roots(["make -C native/x check", "ctest --preset ci"]) == (".",)
    assert native_build_roots(["make -C native/x check", "make check"]) == (".",)

    seeded = native_build_support(repo, ["make -C native/x check", "make check"])

    assert set(seeded) == set(_FILES)


def test_make_dash_c_dot_is_the_repository_root() -> None:
    assert native_build_roots(["make -C . check"]) == (".",)
    assert native_build_roots(["make -C native/.. check"]) == (".",)


def test_pytest_row_still_runs_no_git(
    repo: Path, listed: list[tuple[str, ...]]
) -> None:
    assert native_build_support(repo, ["python -m pytest -q tests/x.py"]) == ()
    assert native_build_roots(["python -m pytest -q tests/x.py"]) == ()
    assert listed == []


def test_make_directory_does_not_seed_untracked_include(repo: Path) -> None:
    (repo / "native" / "x" / "Makefile").write_text(
        "include ../local/untracked.mk\ncheck:\n", encoding="utf-8"
    )
    (repo / "native" / "local").mkdir()
    (repo / "native" / "local" / "untracked.mk").write_text("X=1\n", encoding="utf-8")

    seeded = native_build_support(repo, ["make -C native/x check"])

    assert seeded == tuple(sorted(_X_TREE))


@pytest.mark.parametrize(
    "row",
    [
        "make -C ../outside check",
        "make -C native/../../outside check",
        "make --directory=/abs/path check",
        "make -C C:/abs check",
    ],
)
def test_make_directory_escaping_the_repository_is_refused_by_name(
    repo: Path, row: str
) -> None:
    with pytest.raises(worker_workspace.WorkspaceError) as caught:
        native_build_support(repo, [row])
    assert "validation_native_make_directory_unsafe" in str(caught.value)


@pytest.mark.parametrize("row", ["make check -C", "make --directory= check"])
def test_make_directory_option_without_value_is_refused_by_name(
    repo: Path, row: str
) -> None:
    with pytest.raises(worker_workspace.WorkspaceError) as caught:
        native_build_support(repo, [row])
    assert "validation_native_make_directory_missing" in str(caught.value)


def test_make_directory_without_tracked_files_is_refused_by_name(repo: Path) -> None:
    with pytest.raises(worker_workspace.WorkspaceError) as caught:
        native_build_support(repo, ["make -C native/missing check"])
    assert "validation_native_build_tree_unlisted" in str(caught.value)


def test_make_directory_seed_stays_under_the_file_limit(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The whole repo would exceed this limit; the -C directory does not."""
    monkeypatch.setattr(worker_workspace, "MAX_SEED_FILES", 6)

    assert len(native_build_support(repo, ["make -C native/x check"])) == 5
    with pytest.raises(worker_workspace.WorkspaceError) as caught:
        native_build_support(repo, ["make check"])
    assert "seed_file_limit_exceeded" in str(caught.value)


def test_make_directory_follows_includes_of_in_root_makefiles(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An include inside the -C root is itself followed to includes outside it."""
    monkeypatch.setitem(_FILES, "native/x/inner.mk", "include ../common/rules.mk\n")
    (repo / "native" / "x" / "inner.mk").write_text(_FILES["native/x/inner.mk"], encoding="utf-8")
    (repo / "native" / "x" / "Makefile").write_text("include inner.mk\ncheck:\n", encoding="utf-8")

    seeded = native_build_support(repo, ["make -C native/x check"])

    assert seeded == tuple(sorted((*_X_TREE, "native/x/inner.mk", *_X_INCLUDES)))


@pytest.mark.parametrize(
    "row",
    [
        "make -C native/x -f ../common/rules.mk check",
        "make -C native/x -f../common/rules.mk check",
        "make -C native/x --file=../common/rules.mk check",
        "make -C native/x --makefile ../common/rules.mk check",
    ],
)
def test_make_directory_with_named_makefile_keeps_whole_tree(row: str) -> None:
    """``-f`` may name a makefile outside the -C root, so the root is not narrowed."""
    assert native_build_roots([row]) == (".",)
