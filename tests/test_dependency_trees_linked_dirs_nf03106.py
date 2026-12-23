"""NF-2026-03106: a repository names its own installed directories to link into card trees.

Real links and real deletions with real files; nothing mocks ``rmtree``.  Tests
whose plan goes through git need a working git cwd (see the NF-2026-03088 module).
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

_SRC = Path(__file__).resolve().parents[1] / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from aiworkhub import dependency_trees, worker_workspace  # noqa: E402
from aiworkhub.windows_appcontainer import current_process_is_appcontainer  # noqa: E402

_GIT_IDENTITY = ("-c", "user.email=nf03106@example.invalid", "-c", "user.name=nf03106", "-c", "commit.gpgsign=false")
_COMMANDS = ["python -m pytest -q"]
_SETTING = {"linked_dirs": ["managed_components"]}

requires_git = pytest.mark.skipif(
    current_process_is_appcontainer(),
    reason="validation_unsupported_in_sandbox: git cannot resolve its cwd in the AppContainer lane",
)


@pytest.fixture(params=[pytest.param("real", marks=requires_git), "fake"])
def git_mode(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> pytest.MonkeyPatch | None:
    """``None`` runs a real git repository; the monkeypatch answers git by :func:`_fake_git`."""
    return None if request.param == "real" else monkeypatch


def _git(cwd: Path, *args: str) -> None:
    result = subprocess.run(["git", *_GIT_IDENTITY, *args], cwd=cwd, capture_output=True, text=True)
    assert result.returncode == 0, f"git {args[0]} exit {result.returncode}: {result.stderr.strip()[-400:]}"


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _config(repo: Path, setting: object) -> None:
    _write(repo / ".aiworkhub" / "config" / "project.json", json.dumps(setting))


def _fake_git(patch: pytest.MonkeyPatch, *, tracked: tuple[str, ...], ignored: frozenset[str] | None) -> None:
    """Answer the two git questions the plan asks, where no real git can run.

    ``ls-files`` lists ``tracked`` (never a package manifest); ``check-ignore`` echoes
    every path asked about, or only those in ``ignored``.
    """

    def fake(_repo: Path, args: list[str], stdin: bytes | None = None) -> subprocess.CompletedProcess[bytes]:
        if args[0] == "ls-files":
            rows = () if any(arg.startswith("*") for arg in args) else tracked
            return subprocess.CompletedProcess(args, 0, b"".join(f"{row}\0".encode() for row in rows), b"")
        assert args[0] == "check-ignore"
        asked = [raw for raw in (stdin or b"").split(b"\0") if raw]
        found = [raw for raw in asked if ignored is None or raw.decode() in ignored]
        return subprocess.CompletedProcess(args, 0 if found else 1, b"".join(raw + b"\0" for raw in found), b"")

    patch.setattr(dependency_trees, "_git", fake)


def _repo(
    tmp_path: Path,
    setting: object = _SETTING,
    *,
    mode: pytest.MonkeyPatch | None = None,
    git: bool = True,
    ignore: str = "managed_components/\nthird_party/sdk/\n",
    installed: tuple[str, ...] = ("managed_components", "third_party/sdk"),
    force: tuple[str, ...] = (),
) -> Path:
    """A canonical repository; ``mode`` set answers git through :func:`_fake_git` instead of running it."""
    repo = tmp_path / "canon"
    repo.mkdir()
    _write(repo / ".gitignore", ignore)
    _write(repo / "README.md", "x\n")
    for relative in installed:
        _write(repo / relative / "cmp" / "file.c", "int canonical;\n")
    if setting is not None:
        _config(repo, setting)
    if mode is not None:
        _fake_git(mode, tracked=force, ignored=None if ignore else frozenset())
    elif git:
        _git(repo, "init", "-q")
        _git(repo, "add", ".gitignore", "README.md")
        for path in force:
            _git(repo, "add", "-f", path)
        _git(repo, "commit", "-q", "-m", "init")
    return repo


def _tree(tmp_path: Path) -> Path:
    """``create_workspace``'s shape, sparse: only README is present."""
    tree = tmp_path / "rt" / "req" / "worktree"
    _write(tree / "README.md", "x\n")
    (tree.parent / "home").mkdir()
    return tree


def _record(tree: Path, repo: Path, links: list[dict[str, str]], grants: list[str]) -> None:
    dependency_trees._write_record(
        dependency_trees.record_path(tree),
        {
            "schema_id": dependency_trees.RECORD_SCHEMA_ID,
            "repo": str(repo.resolve()),
            "tree": str(tree.resolve()),
            "links": links,
            "dirs": [],
            "grants": grants,
        },
    )


def _recorded_link(repo: Path, tree: Path, relative: str) -> str:
    """The state ``link`` leaves, built directly: a real link plus its record."""
    canonical = str((repo / relative).resolve())
    _record(tree, repo, [{"path": relative, "target": canonical}], [canonical])
    (tree / relative).parent.mkdir(parents=True, exist_ok=True)
    dependency_trees._make_link(canonical, tree / relative, tree.resolve())
    return canonical


def _intact(repo: Path, relative: str = "managed_components") -> None:
    assert not dependency_trees.is_link(repo / relative)
    assert (repo / relative / "cmp" / "file.c").read_text(encoding="utf-8") == "int canonical;\n"


def _resolves_to(link: Path, target: Path) -> bool:
    return dependency_trees.is_link(link) and os.path.normcase(os.path.realpath(link)) == os.path.normcase(
        os.path.realpath(target)
    )


# ------------------------------------------------------------------- linking


def test_a_configured_directory_is_linked_read_only_and_deletion_keeps_it(
    tmp_path: Path, git_mode: object
) -> None:
    repo = _repo(tmp_path, mode=git_mode)
    tree = _tree(tmp_path)

    result = dependency_trees.link(repo, tree, _COMMANDS)

    assert result["status"] == "linked", result
    assert _resolves_to(tree / "managed_components", repo / "managed_components")
    assert (tree / "managed_components" / "cmp" / "file.c").is_file()
    canonical = str((repo / "managed_components").resolve())
    assert dependency_trees.grant_targets(repo, tree) == [canonical]
    rows = {"managed_components", "managed_components/cmp/file.c", "new.py"}
    assert dependency_trees.drop_links(tree, rows) == {"new.py"}

    worker_workspace._rmtree_workspace_owned(tree.parent)

    assert not os.path.lexists(tree)
    _intact(repo)


def test_unlink_still_removes_the_link_after_the_setting_was_removed(tmp_path: Path, git_mode: object) -> None:
    repo = _repo(tmp_path, mode=git_mode)
    tree = _tree(tmp_path)
    assert dependency_trees.link(repo, tree, _COMMANDS)["status"] == "linked"
    _config(repo, {})  # the entry is gone from project.json, the link is not

    assert dependency_trees.grant_targets(repo, tree) == []
    assert dependency_trees.drop_links(tree, {"managed_components"}) == {"managed_components"}
    assert dependency_trees.unlink(tree.parent) == 1
    assert not os.path.lexists(tree / "managed_components")
    shutil.rmtree(tree.parent)

    assert not os.path.lexists(tree)
    _intact(repo)


def test_a_nested_directory_gets_its_parents_and_they_are_removed_again(
    tmp_path: Path, git_mode: object
) -> None:
    repo = _repo(tmp_path, {"linked_dirs": ["third_party/sdk"]}, mode=git_mode)
    tree = _tree(tmp_path)

    result = dependency_trees.link(repo, tree, _COMMANDS)

    assert result["status"] == "linked", result
    assert (tree / "third_party").is_dir() and not dependency_trees.is_link(tree / "third_party")
    assert _resolves_to(tree / "third_party" / "sdk", repo / "third_party" / "sdk")
    assert dependency_trees.drop_links(tree, {"third_party/sdk/cmp/file.c"}) == set()

    assert dependency_trees.unlink(tree.parent) == 1

    assert not os.path.lexists(tree / "third_party")
    _intact(repo, "third_party/sdk")


@pytest.mark.parametrize("case", ["tracked", "not_ignored", "missing", "present"])
def test_a_directory_that_does_not_qualify_is_not_linked(tmp_path: Path, git_mode: object, case: str) -> None:
    repo = _repo(
        tmp_path,
        mode=git_mode,
        ignore="" if case == "not_ignored" else "managed_components/\n",
        installed=() if case == "missing" else ("managed_components",),
        force=("managed_components/cmp/file.c",) if case == "tracked" else (),
    )
    tree = _tree(tmp_path)
    if case == "present":
        _write(tree / "managed_components" / "own.txt", "own\n")

    assert dependency_trees.link(repo, tree, _COMMANDS) == {"status": "none"}

    assert not dependency_trees.is_link(tree / "managed_components")
    assert not dependency_trees.record_path(tree).exists()
    assert (tree / "managed_components" / "own.txt").is_file() == (case == "present")


def test_a_repository_without_the_setting_behaves_as_before(tmp_path: Path, git_mode: object) -> None:
    repo = _repo(tmp_path, None, mode=git_mode)
    tree = _tree(tmp_path)

    assert dependency_trees.configured_dirs(repo) == []
    assert dependency_trees.link(repo, tree, _COMMANDS) == {"status": "none"}
    assert dependency_trees.install_identity(repo) == []
    assert not os.path.lexists(tree / "managed_components")

    _config(repo, _SETTING)
    identity = dependency_trees.install_identity(repo)
    assert len(identity) == 1 and identity[0].startswith("managed_components:mtime:")


# ------------------------------------------------------------ invalid values


_INVALID = {
    "absolute": (["/abs/dir"], "absolute"),
    "drive": (["C:/dir"], "absolute"),
    "parent": (["../dir"], "dot_or_empty_component"),
    "inner_parent": (["a/../b"], "dot_or_empty_component"),
    "backslash": (["a\\b"], "backslash"),
    "git": ([".git"], "git_metadata"),
    "nested_git": (["a/.git"], "git_metadata"),
    "aiworkhub": ([".aiworkhub/config"], "aiworkhub_metadata"),
    "glob": (["a/*"], "glob"),
    "not_a_list": ("managed_components", "not_a_list"),
    "too_many": ([f"d{index}" for index in range(33)], "too_many"),
}


@pytest.mark.parametrize("case", sorted(_INVALID))
def test_an_invalid_value_is_a_named_skip_and_never_raises(tmp_path: Path, case: str) -> None:
    value, reason = _INVALID[case]
    repo = _repo(tmp_path, {"linked_dirs": value}, git=False)
    tree = _tree(tmp_path)

    result = dependency_trees.link(repo, tree, _COMMANDS)

    assert result["status"] == "skipped"
    assert result["reason"].startswith(f"dependency_tree_config_invalid:{reason}:"), result
    assert not dependency_trees.record_path(tree).exists()


def test_an_invalid_setting_grants_nothing_but_still_removes_every_link(tmp_path: Path) -> None:
    repo = _repo(tmp_path, git=False)
    tree = _tree(tmp_path)
    _recorded_link(repo, tree, "managed_components")
    _config(repo, {"linked_dirs": "managed_components"})

    assert dependency_trees.grant_targets(repo, tree) == []
    assert dependency_trees.unlink(tree) == 1

    assert not os.path.lexists(tree / "managed_components")
    _intact(repo)


# ------------------------------------------------------------- forged records


def test_a_forged_record_cannot_hide_a_link_or_grant_an_unnamed_directory(tmp_path: Path) -> None:
    repo = _repo(tmp_path, git=False)
    tree = _tree(tmp_path)
    (tree / "fixtures").mkdir()
    dependency_trees._make_link(str((tree / "fixtures").resolve()), tree / "ordinary", tree.resolve())
    other = tmp_path / "other"  # outside the request directory, but no setting names the path
    _write(other / "managed_components" / "x.txt", "x\n")
    dependency_trees._make_link(str(other / "managed_components"), tree / "managed_components")
    (tree / "third_party").mkdir()
    dependency_trees._make_link(str(repo / "third_party" / "sdk"), tree / "third_party" / "sdk")  # not named
    _write(repo / "secret" / "key.txt", "secret\n")
    named = str((repo / "managed_components").resolve())
    links = [
        {"path": path, "target": target}
        for path, target in (
            ("ordinary", str((tree / "fixtures").resolve())),
            ("managed_components", str(other / "managed_components")),
            ("third_party/sdk", str(repo / "third_party" / "sdk")),
        )
    ]
    _record(tree, repo, links, [str(repo.resolve() / "secret"), str(other / "managed_components"), named])
    rows = {"ordinary", "ordinary/a.py", "managed_components", "managed_components/x.txt", "third_party/sdk"}

    assert dependency_trees.drop_links(tree, rows) == rows
    assert dependency_trees.grant_targets(repo, tree) == [named]

    # The proof is the setting of the directory the link really points into.
    _config(other, _SETTING)
    assert dependency_trees.drop_links(tree, rows) == rows - {"managed_components", "managed_components/x.txt"}


def test_a_configured_row_is_dropped_only_while_it_is_the_link(tmp_path: Path) -> None:
    repo = _repo(tmp_path, git=False)
    tree = _tree(tmp_path)
    _recorded_link(repo, tree, "managed_components")
    rows = {"managed_components", "managed_components/cmp/file.c", "new.py"}

    assert dependency_trees.drop_links(tree, rows) == {"new.py"}

    dependency_trees._remove_link(tree / "managed_components")
    (tree / "managed_components").mkdir()  # a real candidate directory now
    assert dependency_trees.drop_links(tree, rows) == rows
