"""NF-2026-03388: deny_read keeps a whole folder from a worker as ONE entry.

A real directory that one glob covers whole (``dir/**``, ``dir/**/*``,
``**/out/**``) is a single denied entry: no ``too_many_denied_files`` for a big
folder, no rule on it for Landlock, one inheritable ACE for AppContainer.  The
decision is made from the glob, never from the files present.
"""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from aiworkhub import linux_read_roots as lrr

SID = "S-1-15-2-1-2-3-4-5-6-7"


def _real(path: Path) -> str:
    return os.path.realpath(path)


def _dir_link(target: Path, link: Path) -> None:
    if os.name == "nt":
        import _winapi

        _winapi.CreateJunction(str(target), str(link))
    else:
        os.symlink(target, link, target_is_directory=True)


@pytest.fixture
def root(tmp_path) -> Path:
    base = tmp_path / "repo"
    (base / "src" / "pkg").mkdir(parents=True)
    (base / "src" / "a.py").write_text("a\n", encoding="utf-8")
    (base / "src" / "pkg" / "b.py").write_text("b\n", encoding="utf-8")
    return base


def _fill(folder: Path, count: int) -> None:
    folder.mkdir(parents=True, exist_ok=True)
    for index in range(count):
        (folder / f"f{index}.txt").write_text("x", encoding="utf-8")


def test_folder_over_the_file_cap_is_one_entry_at_create_and_launch(root):
    _fill(root / "src" / "big", lrr.MAX_DENIED_FILES + 76)
    for glob in ("src/**", "src/**/*"):
        denied, unreachable = lrr.scan_deny_read([root], [glob])
        assert denied == [_real(root / "src")] and unreachable == []
        # The create-time call is the same scan (core's one call site).
        assert lrr.validate_read_surface([], [glob], root) == ([], [glob])
    # An explicit cap proves the files add nothing to the count.
    assert lrr.scan_deny_read([root], ["src/**"], max_files=1)[0] == [_real(root / "src")]


def test_wildcard_parent_collapses_each_matching_folder(root):
    for rel in ("a/out", "b/c/out"):
        _fill(root / rel, 3)
    (root / "a" / "keep.txt").write_text("k", encoding="utf-8")
    denied, _ = lrr.scan_deny_read([root], ["**/out/**"])
    assert denied == sorted([_real(root / "a" / "out"), _real(root / "b" / "c" / "out")])


def test_pattern_on_files_never_collapses_the_folder(root):
    denied, _ = lrr.scan_deny_read([root], ["src/*.py"])
    assert denied == [_real(root / "src" / "a.py")]
    # Matching every present file does not make the folder an entry either.
    (root / "only").mkdir()
    (root / "only" / "x.py").write_text("x", encoding="utf-8")
    assert lrr.scan_deny_read([root], ["only/*.py"])[0] == [_real(root / "only" / "x.py")]


def test_scan_root_itself_is_never_collapsed(root):
    denied, _ = lrr.scan_deny_read([root], ["**"])
    assert _real(root) not in denied
    assert _real(root / "src") in denied


def test_file_link_with_outside_target_denies_the_target_too(root, tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    secret = outside / "secret.txt"
    secret.write_text("s", encoding="utf-8")
    try:
        os.symlink(secret, root / "src" / "alias.txt")
    except OSError:
        pytest.skip("file symlinks need a privilege this host does not grant")
    denied, _ = lrr.scan_deny_read([root], ["src/**"])
    assert denied == sorted([_real(root / "src"), _real(secret)])


def test_link_rules_inside_a_denied_folder_are_unchanged(root, tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "x.txt").write_text("x", encoding="utf-8")
    _dir_link(outside, root / "src" / "ext")
    with pytest.raises(lrr.SandboxVisibilityError) as info:
        lrr.scan_deny_read([root], ["src/**"])
    assert str(info.value) == "deny_read_unenforceable_link:src/ext"
    # A granted scan records it instead, exactly as for per-file entries.
    denied, unreachable = lrr.scan_deny_read([root], ["src/**"], granted=[root])
    assert denied == [_real(root / "src")] and unreachable == ["src/ext"]


def test_cycle_link_inside_a_denied_folder_still_refuses(root):
    _dir_link(root / "src", root / "src" / "pkg" / "back")
    with pytest.raises(lrr.SandboxVisibilityError) as info:
        lrr.scan_deny_read([root], ["src/**"])
    assert str(info.value) == "deny_read_cycle_link:src/pkg/back"


def _beneath(path: str, folder: str) -> bool:
    return path == folder or path.startswith(folder + os.sep)


@pytest.fixture
def listing_within_tmp(monkeypatch, tmp_path):
    """The deny-only plan lists every ancestor up to the drive root. What lies beside the
    test's own directory says nothing about the folder rules: a sandboxed runner cannot
    list it, and a long suite run leaves more siblings there than the rule cap allows."""
    real = lrr._list_dir
    base = _real(tmp_path)

    def listing(directory):
        return real(directory) if _beneath(directory, base) else []

    monkeypatch.setattr(lrr, "_list_dir", listing)


def test_landlock_plan_has_no_rule_on_or_beneath_a_denied_folder(root, listing_within_tmp):
    folder = _real(root / "src")
    inner = root / "src" / "pkg"
    for kwargs in ({}, {"allow_roots": [_real(root)]}):
        rules = lrr.plan_read_layer(read_roots=[str(inner)], denied=[folder], **kwargs)
        assert rules
        assert not [path for path, _ in rules if _beneath(path, folder)]
        if kwargs:  # the allow root above the folder is split, not granted whole
            assert (_real(root), lrr.LANDLOCK_ACCESS_FS_READ_DIR) in rules


def test_landlock_entry_inside_a_denied_folder_is_redundant(root, listing_within_tmp):
    folder = _real(root / "src")
    inner = _real(root / "src" / "a.py")
    rules = lrr.plan_read_layer(read_roots=[], denied=[folder, inner])
    assert not [path for path, _ in rules if _beneath(path, folder)]


def test_appcontainer_ace_for_a_folder_is_inheritable_and_a_file_is_not(root):
    folder = str(root / "src")
    file = str(root / "src" / "a.py")
    assert lrr.appcontainer_deny_argv(folder, SID)[-2] == f"*{SID}:(OI)(CI)(R)"
    assert lrr.appcontainer_deny_argv(file, SID)[-2] == f"*{SID}:(R)"


def test_appcontainer_folder_entry_also_denies_a_protected_descendant(root):
    calls: list[list[str]] = []

    def run(argv, **_kwargs):
        calls.append(list(argv))
        return SimpleNamespace(returncode=0)

    folder = _real(root / "src")
    inner = str(root / "src" / "pkg")
    refused = lrr.apply_appcontainer_deny(
        [folder], SID, roots=[root], run=run, protected_dirs=lambda path: [inner]
    )
    assert refused == []
    assert [(call[1], call[3]) for call in calls] == [
        (folder, f"*{SID}:(OI)(CI)(R)"),
        (inner, f"*{SID}:(OI)(CI)(R)"),
    ]


def test_receipt_counts_entries_and_directories(root, tmp_path, listing_within_tmp):
    _fill(root / "src" / "big", 5)
    _argv, receipt, _spec = lrr.prepare_launch_visibility(
        backend="landlock",
        worktree=root,
        repo=root,
        read_roots=[],
        deny_read=["src/**", "src/a.py"],
        plan_path=tmp_path / "plan.json",
        worker_argv=["worker"],
        write_plan=lambda _path, _doc: None,
    )
    assert receipt["denied_file_count"] == 1
    assert receipt["denied_directory_count"] == 1
    off = lrr.prepare_launch_visibility(
        backend="landlock",
        worktree=root,
        repo=root,
        read_roots=[],
        deny_read=["src/*.py"],
        plan_path=tmp_path / "plan.json",
        worker_argv=["worker"],
        write_plan=lambda _path, _doc: None,
    )[1]
    assert off["denied_file_count"] == 1 and off["denied_directory_count"] == 0


def test_too_many_files_hint_names_the_pattern_and_the_way_out(root):
    for name in ("a.env", "b.env", "c.env"):
        (root / "src" / name).write_text("E", encoding="utf-8")
    with pytest.raises(lrr.SandboxVisibilityError) as info:
        lrr.scan_deny_read([root], ["*.env"], max_files=2)
    assert str(info.value) == "deny_read_refused:too_many_denied_files:>2"
    assert "'*.env'" in info.value.hint and "dir/**" in info.value.hint
    assert "narrow the pattern" in info.value.hint


def test_scan_cap_hint_names_the_busiest_folder(root):
    _fill(root / "src" / "big", 40)
    with pytest.raises(lrr.SandboxVisibilityError) as info:
        lrr.scan_deny_read([root], ["**/*.zzz"], max_entries=20)
    assert str(info.value) == "deny_read_refused:scan_cap_exceeded:>20"
    assert "'src'" in info.value.hint and "src/**" in info.value.hint


@pytest.mark.skipif(shutil.which("git") is None, reason="git is not installed")
def test_git_ignored_folder_is_not_walked_at_create(tmp_path, monkeypatch):
    repo = tmp_path / "gitrepo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True, stdin=subprocess.DEVNULL)
    (repo / ".gitignore").write_text("build/\n", encoding="utf-8")
    _fill(repo / "build", 60)
    _fill(repo / "src", 2)
    scan = lrr.scan_deny_read

    def capped(roots, globs, **kwargs):
        return scan(roots, globs, **{**kwargs, "max_entries": 30})

    monkeypatch.setattr(lrr, "scan_deny_read", capped)
    assert lrr.validate_read_surface([], ["**/*.txt"], repo) == ([], ["**/*.txt"])
    # Without git's answer the scan is the old one and the cap refuses.
    monkeypatch.setattr(lrr, "_git_ignored_dirs", lambda _root: frozenset())
    with pytest.raises(lrr.SandboxVisibilityError) as info:
        lrr.validate_read_surface([], ["**/*.txt"], repo)
    assert info.value.code == "deny_read_refused:scan_cap_exceeded"


def test_without_git_the_ignored_folder_scan_is_unchanged(tmp_path):
    plain = tmp_path / "plain"
    _fill(plain / "build", 60)
    assert lrr._git_ignored_dirs(plain) == frozenset()
    with pytest.raises(lrr.SandboxVisibilityError):
        lrr.scan_deny_read([plain], ["**/*.txt"], max_entries=30)
