"""NF-2026-02763: a card's materialize globs seed untracked canonical files.

Sparse checkout (``worker_materialize.checkout_policy``) only ever writes
TRACKED files at HEAD, so an untracked canonical file under a
card's ``materialize`` glob never reached the worker worktree.  The live-tree
overlay (``_declared_workspace_seed_closure``) now also expands the card's OWN
validated materialize globs -- never the repo default list -- so:

* an untracked file under the glob is in the worktree with its live bytes, and
  is not reported as a candidate change; a git-IGNORED file is seeded only when
  the entry itself names an ignored place (NF-2026-03382), never because a
  covering glob such as ``configs/**`` matches it;
* a card whose materialize was amended to add the glob gets the file on the
  next workspace;
* a card without materialize seeds exactly as before.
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

from aiworkhub import worker_workspace  # noqa: E402
from aiworkhub.worker_materialize import (  # noqa: E402
    card_materialize_globs,
    materialize_overlay_seedable,
    validate_card_checkout,
)
from aiworkhub.worker_workspace_validation_authority import (  # noqa: E402
    _declared_workspace_seed_closure,
)

TRACKED = {
    "src/app.py": "VALUE = 1\n",
    "configs/a.json": '{"a": 1}\n',
    ".gitignore": ".aiworkhub/runtime/\n*.local\n",
}
UNTRACKED = "configs/local.json"
UNTRACKED_TEXT = '{"local": true}\n'
IGNORED = "configs/cache.local"
IGNORED_TEXT = "ignored bytes\n"


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=repo, check=True, capture_output=True, text=True
    ).stdout


def _repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "a@b.c")
    _git(repo, "config", "user.name", "tester")
    for relative, text in TRACKED.items():
        target = repo / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8", newline="\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "initial")
    # Written AFTER the commit: canonical files git does not track.
    (repo / UNTRACKED).write_text(UNTRACKED_TEXT, encoding="utf-8", newline="\n")
    (repo / IGNORED).write_text(IGNORED_TEXT, encoding="utf-8", newline="\n")
    status = _git(repo, "status", "--porcelain", "--untracked-files=all")
    assert UNTRACKED in status
    assert IGNORED not in status
    return repo


def _card(**extra) -> dict:
    return {
        "allowed_writes": ["src/app.py"],
        "required_outputs": [],
        "read_first": [],
        "immutable_inputs": [],
        **extra,
    }


@pytest.fixture
def workspaces():
    created: list = []
    yield created
    for workspace in created:
        worker_workspace.cleanup_workspace(workspace.repo, workspace.path, workspace.home)


def _create(repo: Path, request_id: str, card: dict, created: list):
    workspace = worker_workspace.create_workspace(repo, request_id, card, "validation")
    created.append(workspace)
    return workspace


def _read(path: Path) -> str:
    return path.read_bytes().decode("utf-8")


def test_untracked_files_under_a_materialize_glob_are_seeded_ignored_ones_are_not(
    tmp_path, workspaces
):
    repo = _repo(tmp_path)
    workspace = _create(
        repo, "req-nf02763-glob", _card(materialize=["configs/**"]), workspaces
    )
    assert _read(workspace.path / UNTRACKED) == UNTRACKED_TEXT
    # NF-2026-03382: ``configs/**`` merely covers the ignored file.
    assert not (workspace.path / IGNORED).exists()
    assert _read(workspace.path / "configs/a.json") == TRACKED["configs/a.json"]
    assert worker_workspace.changed_paths(workspace) == []


def test_an_exact_materialize_entry_seeds_the_ignored_file_it_names(tmp_path, workspaces):
    repo = _repo(tmp_path)
    workspace = _create(
        repo, "req-nf02763-exact", _card(materialize=[IGNORED]), workspaces
    )
    assert _read(workspace.path / IGNORED) == IGNORED_TEXT
    assert worker_workspace.changed_paths(workspace) == []


def test_literal_directory_materialize_entry_seeds_its_untracked_files(
    tmp_path, workspaces
):
    repo = _repo(tmp_path)
    workspace = _create(
        repo, "req-nf02763-dir", _card(materialize=["configs"]), workspaces
    )
    assert _read(workspace.path / UNTRACKED) == UNTRACKED_TEXT
    assert worker_workspace.changed_paths(workspace) == []


def test_amended_materialize_seeds_the_file_on_the_next_workspace(
    tmp_path, workspaces
):
    repo = _repo(tmp_path)
    card = _card()
    before = _create(repo, "req-nf02763-pre", card, workspaces)
    assert not (before.path / UNTRACKED).exists()
    card["materialize"] = ["configs/*.json"]  # the amendment
    after = _create(repo, "req-nf02763-post", card, workspaces)
    assert _read(after.path / UNTRACKED) == UNTRACKED_TEXT
    assert not (after.path / IGNORED).exists()  # outside the amended glob


def test_card_without_materialize_seeds_exactly_as_before(tmp_path, workspaces):
    repo = _repo(tmp_path)
    allowed = ("src/app.py",)
    for card in (_card(), _card(materialize=None), _card(materialize=[])):
        live, support, seeded = _declared_workspace_seed_closure(repo, card, allowed)
        for rows in (live, support, seeded):
            assert UNTRACKED not in rows
            assert IGNORED not in rows
        assert (live, support, seeded) == _declared_workspace_seed_closure(
            repo, _card(), allowed
        )
    workspace = _create(repo, "req-nf02763-none", _card(), workspaces)
    assert not (workspace.path / UNTRACKED).exists()
    assert not (workspace.path / IGNORED).exists()
    assert worker_workspace.changed_paths(workspace) == []


def test_repo_default_materialize_does_not_seed_untracked_files(tmp_path):
    # Only the card's OWN globs widen the live overlay, never the repo default.
    repo = _repo(tmp_path)
    config = repo / ".aiworkhub" / "config" / "project.json"
    config.parent.mkdir(parents=True, exist_ok=True)
    config.write_text('{"worker_materialize": ["configs/**"]}\n', encoding="utf-8")
    live, support, seeded = _declared_workspace_seed_closure(
        repo, _card(), ("src/app.py",)
    )
    assert UNTRACKED not in seeded
    assert UNTRACKED not in live


EXCLUDED = (
    "configs/node_modules/x.js",
    "configs/.venv/y.py",
    "configs/venv/z.py",
    "configs/.aiworkhub/state.json",
    "configs/.scratch/notes.txt",
    "configs/__pycache__/m.pyc",
    "configs/.env",
    "configs/.env.production",
)


def test_bulk_and_secret_trees_under_a_materialize_glob_are_not_seeded(
    tmp_path, workspaces
):
    repo = _repo(tmp_path)
    for relative in EXCLUDED:
        target = repo / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("must not seed\n", encoding="utf-8", newline="\n")
    card = _card(materialize=["configs/**"])
    _live, _support, seeded = _declared_workspace_seed_closure(
        repo, card, ("src/app.py",)
    )
    assert UNTRACKED in seeded
    assert not set(EXCLUDED) & set(seeded)
    workspace = _create(repo, "req-nf02763-excluded", card, workspaces)
    assert _read(workspace.path / UNTRACKED) == UNTRACKED_TEXT
    for relative in EXCLUDED:
        assert not (workspace.path / relative).exists(), relative


def test_symlinked_directory_under_a_materialize_glob_seeds_nothing_outside(
    tmp_path, workspaces
):
    repo = _repo(tmp_path)
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.txt").write_text("outside bytes\n", encoding="utf-8")
    try:
        os.symlink(outside, repo / "configs" / "linked", target_is_directory=True)
    except (OSError, NotImplementedError) as exc:
        pytest.skip(f"directory symlinks unavailable on this host: {exc}")
    leaked = "configs/linked/secret.txt"
    assert not materialize_overlay_seedable(repo, leaked)
    card = _card(materialize=["configs/**"])
    _live, _support, seeded = _declared_workspace_seed_closure(
        repo, card, ("src/app.py",)
    )
    assert UNTRACKED in seeded
    assert not [row for row in seeded if row.startswith("configs/linked")]
    workspace = _create(repo, "req-nf02763-symlink", card, workspaces)
    assert _read(workspace.path / UNTRACKED) == UNTRACKED_TEXT
    assert not (workspace.path / leaked).exists()


def test_request_materialize_audit_is_the_validated_glob_list():
    raw = ["configs/**", "configs/**", "src/app.py"]
    card = _card(materialize=raw)
    audit = card_materialize_globs(card)
    assert audit == validate_card_checkout(raw, None)[0]
    assert audit == ["configs/**", "src/app.py"]
    assert audit != raw
    assert card_materialize_globs(_card()) == []
    # The launch request record takes its audit value from this same helper,
    # the very call the seed overlay makes, never the raw card value.
    launcher = (_SRC / "aiworkhub" / "process_launcher_launch_isolated.py").read_text(
        encoding="utf-8"
    )
    assert "from .worker_materialize import card_materialize_globs" in launcher
    assert "declared_materialize = card_materialize_globs(card)" in launcher
    assert '"materialize": declared_materialize,' in launcher
    assert 'raw_materialize = card.get("materialize")' not in launcher


def test_a_vetted_name_with_glob_characters_is_not_expanded_again(tmp_path):
    # ``configs/.en[v]`` is itself seedable, but globbing it a second time
    # would match ``configs/.env``, which the denylist refused.
    repo = _repo(tmp_path)
    (repo / "configs" / ".en[v]").write_text("vetted\n", encoding="utf-8")
    (repo / "configs" / ".env").write_text("SECRET=1\n", encoding="utf-8")
    _live, _support, seeded = _declared_workspace_seed_closure(
        repo, _card(materialize=["configs/**"]), ("src/app.py",)
    )
    assert "configs/.en[v]" in seeded
    assert "configs/.env" not in seeded


def test_the_bulk_and_secret_denylist_ignores_case(tmp_path):
    repo = _repo(tmp_path)
    for relative in (
        "configs/.ENV",
        "configs/.Env.production",
        "configs/.VENV/y.py",
        "configs/.AIWORKHUB/state.json",
        "configs/Node_Modules/x.js",
        "configs/envs/.env/pyvenv.cfg",
        "configs/.Env.local/key.txt",
    ):
        # The file exists, so only the denylist can refuse it.
        target = repo / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("must not seed\n", encoding="utf-8", newline="\n")
        assert target.is_file()
        assert not materialize_overlay_seedable(repo, relative), relative
