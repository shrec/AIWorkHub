"""NF-2026-01089: a ``read_roots`` card keeps the project manifest readable.

On a hosted Linux project the worker MCP's Source Graph call failed with
``authority_registry_unresolved:source_graph.source_graph:manifest_unreadable:
<repo>/.aiworkhub/project.json``: the Landlock read allow-list granted only the
two NF-2026-01057 config files, so ``repository_state.inspect_repository``
could not open the manifest (and ``storage_registry.load_storage_registry``
would have failed next on ``.aiworkhub/config/storage.json``).

``_worker_config_grants`` now grants both files file by file and read-only,
with the same realpath / isfile / ``deny_read`` precedence as the existing
grants.  Every test here is a pure ruleset-construction test and runs on every
OS.
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from aiworkhub import feature_settings
from aiworkhub import linux_read_roots as lrr
from aiworkhub.linux_kernel_abi import (
    LANDLOCK_ACCESS_FS_READ_DIR,
    LANDLOCK_ACCESS_FS_READ_FILE,
)
from aiworkhub.repository_state import PROJECT_MANIFEST_REL
from aiworkhub.source_graph import IGNORE_CONFIG_RELATIVE_PATH
from aiworkhub.storage_registry import STORAGE_REGISTRY_REL

READ_FILE = LANDLOCK_ACCESS_FS_READ_FILE
READ_DIR = LANDLOCK_ACCESS_FS_READ_DIR


def _write(path: Path, text: str = "x") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _real(path: Path | str) -> str:
    return os.path.realpath(path)


def _covering(path: Path | str, rules, right: int) -> list[tuple[str, int]]:
    """The rules granting ``right`` on ``path`` (exact or beneath a rule path)."""
    real = os.path.normcase(_real(path))
    hits = []
    for rule_path, rights in rules:
        base = os.path.normcase(rule_path)
        if rights & right and (real == base or real.startswith(base.rstrip("\\/") + os.sep)):
            hits.append((rule_path, rights))
    return hits


def _layout(tmp_path: Path) -> SimpleNamespace:
    """A hosted repo with its manifest and config, a linked worktree and a card root."""
    repo = tmp_path / "repo"
    gitdir = repo / ".git" / "worktrees" / "wt"
    _write(gitdir / "commondir", "../..\n")
    _write(gitdir / "HEAD", "0123456789abcdef\n")
    worktree = tmp_path / "wt"
    _write(worktree / ".git", f"gitdir: {gitdir}\n")
    return SimpleNamespace(
        repo=repo,
        worktree=worktree,
        worker_temp=repo / ".aiworkhub" / "temp" / "worker" / "rid",
        request_home=tmp_path / "request" / "home",
        card=tmp_path / "card",
        card_file=_write(tmp_path / "card" / "ok.csv", "1"),
        worktree_file=_write(worktree / "mod.py", "print(1)\n"),
        manifest=_write(repo / PROJECT_MANIFEST_REL, "{}"),
        storage=_write(repo / STORAGE_REGISTRY_REL, "{}"),
        features=_write(repo / feature_settings.SETTINGS_RELATIVE_PATH, "{}"),
        source_graph=_write(repo / IGNORE_CONFIG_RELATIVE_PATH, "{}"),
        other_config=_write(repo / ".aiworkhub" / "config" / "model_settings.json", "{}"),
        other_hub_file=_write(repo / ".aiworkhub" / "notes.json", "{}"),
        runtime_file=_write(repo / ".aiworkhub" / "runtime" / "secret.json", "{}"),
        checkout_file=_write(repo / "README.md", "checkout"),
    )


def _landlock_exec_argv(lay: SimpleNamespace) -> list[str]:
    """The shape worker_workspace.sandbox_argv builds for the Landlock backend."""
    lay.worker_temp.mkdir(parents=True, exist_ok=True)
    lay.request_home.mkdir(parents=True, exist_ok=True)
    return [
        sys.executable,
        "/pkg/aiworkhub/worker_workspace.py",
        "--landlock-exec",
        "--workspace", str(lay.worktree),
        "--home", str(lay.request_home),
        "--allow", "src/**",
        "--worker-temp", str(lay.worker_temp),
        "--",
        os.path.abspath(os.path.join(os.sep, "nonexistent", "bin", "claude")),
        "-p",
    ]


@pytest.fixture
def account_home(tmp_path, monkeypatch):
    home = os.path.realpath(tmp_path / "account")
    monkeypatch.setattr(lrr, "_account_home", lambda: home)
    return home


def _allow(lay: SimpleNamespace, deny_read=()) -> list[str]:
    allow, _dropped = lrr.read_allow_set(
        worktree=lay.worktree,
        repo=lay.repo,
        read_roots=[str(lay.card)],
        worker_argv=_landlock_exec_argv(lay),
        deny_read=list(deny_read),
    )
    return allow


def _launch_rules(lay: SimpleNamespace, tmp_path: Path, monkeypatch, deny_read=()):
    """The read-layer rules ``prepare_launch_visibility`` writes for a launch."""
    captured: list[list[tuple[str, int]]] = []
    original = lrr.plan_read_layer

    def spy(**kwargs):
        rules = original(**kwargs)
        captured.append(list(rules))
        return rules

    monkeypatch.setattr(lrr, "plan_read_layer", spy)
    _argv, receipt, _spec = lrr.prepare_launch_visibility(
        backend="landlock",
        worktree=lay.worktree,
        repo=lay.repo,
        read_roots=[str(lay.card)],
        deny_read=list(deny_read),
        plan_path=tmp_path / "req.read-layer.json",
        worker_argv=_landlock_exec_argv(lay),
        write_plan=lambda path, doc: Path(path).write_text(json.dumps(doc), encoding="utf-8"),
    )
    assert receipt["read_allowlist"] == "landlock_allow_list"
    (rules,) = captured
    return rules


def test_manifest_path_is_the_repository_state_constant():
    assert PROJECT_MANIFEST_REL.as_posix() == ".aiworkhub/project.json"


def test_allow_set_grants_project_manifest_file_granular(tmp_path, account_home):
    lay = _layout(tmp_path)
    allow = _allow(lay)
    assert _real(lay.manifest) in allow
    assert _real(lay.storage) in allow
    # Never the repository, the hub directory, its config directory or siblings.
    for broader in (lay.repo, lay.repo / ".aiworkhub", lay.repo / ".aiworkhub" / "config"):
        assert _real(broader) not in allow, broader
    for sibling in (lay.other_config, lay.other_hub_file, lay.runtime_file):
        assert _real(sibling) not in allow, sibling


def test_ruleset_grants_manifest_read_file_only(tmp_path, account_home, monkeypatch):
    lay = _layout(tmp_path)
    rules = _launch_rules(lay, tmp_path, monkeypatch)
    for granted in (lay.manifest, lay.storage):
        hits = _covering(granted, rules, READ_FILE)
        assert hits == [(_real(granted), READ_FILE)], (granted, hits)
    # .aiworkhub/ itself and the repo root are not readable directories.
    for directory in (lay.repo, lay.repo / ".aiworkhub", lay.repo / ".aiworkhub" / "config"):
        assert not _covering(directory, rules, READ_DIR), directory
        assert not _covering(directory, rules, READ_FILE), directory
    for hidden in (lay.other_config, lay.other_hub_file, lay.runtime_file, lay.checkout_file):
        assert not _covering(hidden, rules, READ_FILE), hidden
    # The existing grants are untouched.
    for kept in (lay.features, lay.source_graph, lay.worktree_file, lay.card_file):
        assert _covering(kept, rules, READ_FILE), kept


@pytest.mark.parametrize(
    "glob, denied",
    [
        (".aiworkhub/project.json", ("manifest",)),
        (".aiworkhub/config/storage.json", ("storage",)),
        (".aiworkhub", ("manifest", "storage")),
        (".aiworkhub/**", ("manifest", "storage")),
    ],
)
def test_deny_read_wins_over_the_manifest_grant(tmp_path, account_home, monkeypatch, glob, denied):
    lay = _layout(tmp_path)
    allow = _allow(lay, deny_read=[glob])
    rules = _launch_rules(lay, tmp_path, monkeypatch, deny_read=[glob])
    for name in ("manifest", "storage"):
        path = getattr(lay, name)
        if name in denied:
            assert _real(path) not in allow, (glob, name)
            assert not _covering(path, rules, READ_FILE), (glob, name)
        else:
            assert _real(path) in allow, (glob, name)
            assert _covering(path, rules, READ_FILE), (glob, name)


def test_missing_manifest_is_not_granted(tmp_path, account_home):
    lay = _layout(tmp_path)
    lay.manifest.unlink()
    allow = _allow(lay)
    assert _real(lay.manifest) not in allow
    assert _real(lay.storage) in allow


def test_symlinked_manifest_is_never_granted(tmp_path, account_home):
    lay = _layout(tmp_path)
    outside = _write(tmp_path / "outside" / "project.json", "{}")
    lay.manifest.unlink()
    try:
        lay.manifest.symlink_to(outside)
    except (OSError, NotImplementedError) as exc:
        pytest.skip(f"symlink creation unavailable: {type(exc).__name__}")
    allow = _allow(lay)
    assert _real(outside) not in allow
    assert str(lay.manifest) not in allow
    assert _real(lay.features) in allow
