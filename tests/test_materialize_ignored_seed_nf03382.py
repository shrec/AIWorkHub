"""NF-2026-03382: a materialize glob never seeds a git-ignored file it does not name.

A card's ``materialize`` entry overlays live canonical files into the worker's
tree.  A git-ignored file (untracked AND ignored; a tracked file never is) is
overlaid only when the entry itself names an ignored place: its literal path
before the first glob component is ignored or inside an ignored directory, or
it is the exact file.  An entry that merely COVERS the ignored file does not
seed it.  Creation names what a seeding glob leaves out as ``git_ignored:``.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

_SRC = Path(__file__).resolve().parents[1] / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from aiworkhub import worker_materialize, worker_workspace  # noqa: E402
from aiworkhub.worker_materialize import (  # noqa: E402
    MATERIALIZE_UNSEEDED_MAX,
    materialize_unseeded_entries,
)
from aiworkhub.worker_workspace_validation_authority import (  # noqa: E402
    _declared_workspace_seed_closure,
)

GITIGNORE = (
    "srv/data/\nbuild/generated/\n.scratch/\n*.local\nnode_modules/\nall/ünï cøde/\n"
)
UNICODE_DIR = "all/ünï cøde"


def _git(repo: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-c", "protocol.file.allow=always", *args],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
    )


def _write(path: Path, text: str = "bytes\n") -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="\n")


def _init(repo: Path) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "a@b.c")
    _git(repo, "config", "user.name", "tester")


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    _init(root)
    _write(root / ".gitignore", GITIGNORE)
    _write(root / "src" / "app.py", "VALUE = 1\n")
    _write(root / "srv" / "app.py", "APP = 1\n")
    _write(root / "srv" / "data" / "t.txt", "tracked inside an ignored directory\n")
    _git(root, "add", "-A")
    _git(root, "add", "-f", "srv/data/t.txt")
    _git(root, "commit", "-q", "-m", "initial")
    # Written after the commit: canonical files git does not track.
    _write(root / "srv" / "new.py", "NEW = 1\n")  # untracked, not ignored
    _write(root / "srv" / "data" / "token", "SECRET\n")
    _write(root / "srv" / "data" / "db.sqlite", "db\n")
    _write(root / "srv" / "x.local", "local\n")
    _write(root / "srv" / "node_modules" / "x.js", "denied\n")
    _write(root / "build" / "generated" / "a.h", "a\n")
    _write(root / "build" / "generated" / "b.bin", "b\n")
    _write(root / "build" / "plain.h", "plain\n")
    _write(root / ".scratch" / "d1" / "data" / "a.txt", "scratch\n")
    _write(root / UNICODE_DIR / "tok en", "unicode secret\n")
    _write(root / "all" / "plain.txt", "plain\n")
    _write(root / "onlyign" / "a.local", "only ignored\n")
    return root


def _card(**extra) -> dict:
    return {
        "allowed_writes": ["src/app.py"],
        "required_outputs": [],
        "read_first": [],
        "immutable_inputs": [],
        **extra,
    }


def _seeded(root: Path, globs: list[str] | None) -> list[str]:
    card = _card() if globs is None else _card(materialize=globs)
    return list(_declared_workspace_seed_closure(root, card, ("src/app.py",))[2])


@pytest.fixture
def check_ignore_calls(monkeypatch: pytest.MonkeyPatch) -> list[list[str]]:
    calls: list[list[str]] = []
    real = subprocess.run

    def spy(args, *a, **k):
        if isinstance(args, (list, tuple)) and "check-ignore" in args:
            calls.append(list(args))
        return real(args, *a, **k)

    monkeypatch.setattr(subprocess, "run", spy)
    return calls


def test_a_covering_glob_seeds_untracked_files_but_not_ignored_ones(repo: Path) -> None:
    rows = _seeded(repo, ["srv/**"])

    assert "srv/app.py" in rows
    assert "srv/new.py" in rows
    assert "srv/data/t.txt" in rows  # tracked inside an ignored directory
    for left_out in ("srv/data/token", "srv/data/db.sqlite", "srv/x.local"):
        assert left_out not in rows
    assert not [row for row in rows if "node_modules" in row]


def test_a_covering_glob_builds_a_workspace_without_the_ignored_files(
    repo: Path,
) -> None:
    workspace = worker_workspace.create_workspace(
        repo, "req-nf03382-ws", _card(materialize=["srv/**"]), "validation"
    )
    try:
        assert (workspace.path / "srv" / "app.py").read_bytes() == b"APP = 1\n"
        assert (workspace.path / "srv" / "new.py").read_bytes() == b"NEW = 1\n"
        assert not (workspace.path / "srv" / "data" / "token").exists()
        assert not (workspace.path / "srv" / "x.local").exists()
        assert worker_workspace.changed_paths(workspace) == []
    finally:
        worker_workspace.cleanup_workspace(workspace.repo, workspace.path, workspace.home)


def test_creation_names_what_a_seeding_glob_leaves_out(repo: Path) -> None:
    entries = materialize_unseeded_entries(repo, ["srv/**"])

    assert entries == ["git_ignored:srv/data", "git_ignored:srv/x.local"]


def test_creation_names_each_path_once_and_never_a_denylisted_name(repo: Path) -> None:
    entries = materialize_unseeded_entries(repo, ["srv/**", "srv/*/token", "srv/*/db.sqlite"])

    assert entries == ["git_ignored:srv/data", "git_ignored:srv/x.local"]
    assert not [entry for entry in entries if "node_modules" in entry]


def test_a_glob_with_only_ignored_matches_is_named_not_denied(repo: Path) -> None:
    assert materialize_unseeded_entries(repo, ["onlyign/**"]) == [
        "git_ignored:onlyign/a.local"
    ]


def test_the_advisory_stays_inside_its_bound(repo: Path) -> None:
    for index in range(MATERIALIZE_UNSEEDED_MAX + 10):
        _write(repo / "many" / f"f{index}.local")

    entries = materialize_unseeded_entries(repo, ["many/**"])

    assert len(entries) == MATERIALIZE_UNSEEDED_MAX
    assert len(set(entries)) == len(entries)
    assert all(entry.startswith("git_ignored:many/f") for entry in entries)


def test_an_entry_naming_an_ignored_place_still_seeds_it(repo: Path) -> None:
    assert "srv/data/token" in _seeded(repo, ["srv/data/**"])
    assert "srv/data/db.sqlite" in _seeded(repo, ["srv/data/**"])
    generated = [row for row in _seeded(repo, ["build/generated/*.h"]) if "build/" in row]
    assert generated == ["build/generated/a.h"]
    assert "srv/data/token" in _seeded(repo, ["srv/data/token"])
    assert "srv/data/token" not in _seeded(repo, ["srv/data/db.sqlite"])
    assert "srv/data/token" in _seeded(repo, ["srv/data"])  # literal directory, ignored


def test_one_entry_may_seed_what_another_only_covers(repo: Path) -> None:
    rows = _seeded(repo, ["srv/**", "srv/data/token"])

    assert "srv/data/token" in rows
    assert "srv/data/db.sqlite" not in rows
    assert "srv/x.local" not in rows


def test_a_scratch_glob_still_seeds_inside_an_ignored_scratch_directory(repo: Path) -> None:
    rows = [row for row in _seeded(repo, [".scratch/d1/data/**"]) if row.startswith(".scratch/")]

    assert rows == [".scratch/d1/data/a.txt"]


def test_names_with_spaces_and_non_ascii_characters_travel_intact(repo: Path) -> None:
    covering = _seeded(repo, ["all/**"])
    assert "all/plain.txt" in covering
    assert f"{UNICODE_DIR}/tok en" not in covering
    assert materialize_unseeded_entries(repo, ["all/**"]) == [f"git_ignored:{UNICODE_DIR}"]
    assert f"{UNICODE_DIR}/tok en" in _seeded(repo, [f"{UNICODE_DIR}/**"])


def test_a_covered_submodule_with_an_ignored_file_neither_fails_nor_seeds_it(
    tmp_path: Path,
) -> None:
    inner = tmp_path / "inner"
    _init(inner)
    _write(inner / ".gitignore", "secret.local\n")
    _write(inner / "lib.py", "LIB = 1\n")
    _git(inner, "add", "-A")
    _git(inner, "commit", "-q", "-m", "inner")
    outer = tmp_path / "outer"
    _init(outer)
    _write(outer / "src" / "app.py", "VALUE = 1\n")
    _git(outer, "add", "-A")
    _git(outer, "commit", "-q", "-m", "outer")
    added = subprocess.run(
        ["git", "-c", "protocol.file.allow=always", "submodule", "add", str(inner), "sub"],
        cwd=outer,
        capture_output=True,
        text=True,
        check=False,
    )
    if added.returncode != 0:
        pytest.skip(f"git submodule add unavailable: {added.stderr[:200]}")
    _git(outer, "commit", "-q", "-m", "add submodule")
    _write(outer / "sub" / "secret.local", "SECRET\n")
    _write(outer / "sub" / "new.txt", "untracked, not ignored\n")

    rows = _seeded(outer, ["sub/**"])

    assert "sub/new.txt" in rows
    assert "sub/secret.local" not in rows
    assert "sub/secret.local" in _seeded(outer, ["sub/secret.local"])


def test_a_card_without_materialize_starts_no_ignore_process(
    repo: Path, check_ignore_calls: list, monkeypatch: pytest.MonkeyPatch
) -> None:
    def refuse(*_args, **_kwargs):
        raise AssertionError("git must not be asked")

    monkeypatch.setattr(worker_materialize, "_git_check_ignore", refuse)

    baseline = _seeded(repo, None)
    assert _seeded(repo, []) == baseline
    assert not [row for row in baseline if row.startswith("srv/data/token")]
    assert check_ignore_calls == []


def test_one_ignore_process_serves_every_entry_of_a_repository(
    repo: Path, check_ignore_calls: list
) -> None:
    _seeded(repo, ["srv/**", "srv/data/token", "build/generated/*.h", "src/app.py", "all/**"])

    assert len(check_ignore_calls) == 1


def test_a_source_root_that_is_no_repository_keeps_seeding_everything(
    tmp_path: Path, check_ignore_calls: list
) -> None:
    plain = tmp_path / "plain"
    _write(plain / ".gitignore", "*.local\n")
    _write(plain / "src" / "app.py", "VALUE = 1\n")
    _write(plain / "srv" / "x.local", "local\n")

    assert "srv/x.local" in _seeded(plain, ["srv/**"])
    assert check_ignore_calls == []


def test_a_git_failure_inside_a_repository_refuses_never_seeds(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    real = subprocess.run

    def broken(args, *a, **k):
        if isinstance(args, (list, tuple)) and "check-ignore" in args:
            return subprocess.CompletedProcess(args, 128, b"", b"fatal: boom")
        return real(args, *a, **k)

    monkeypatch.setattr(subprocess, "run", broken)

    with pytest.raises(worker_workspace.WorkspaceError, match="materialize_ignore_unknown"):
        _seeded(repo, ["srv/**"])
    assert materialize_unseeded_entries(repo, ["srv/**"]) == []


def test_a_source_whose_read_fails_refuses_with_read_source_failed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = tmp_path / "locked.txt"
    source.write_bytes(b"held by another process\n")
    destination = tmp_path / "out" / "locked.txt"

    def locked(_fd: int, _size: int) -> bytes:
        raise PermissionError("locked by another process")

    with monkeypatch.context() as patched:  # only around the call: pytest reads fds too
        patched.setattr(os, "read", locked)
        with pytest.raises(worker_workspace.WorkspaceError) as caught:
            worker_workspace._copy_one(source, destination)

    assert str(caught.value).startswith(f"read_source_failed:{source}:")
    assert not destination.exists()


