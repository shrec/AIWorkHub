"""NF-2026-01057: a ``read_roots`` card keeps the worker MCP's config readable.

On 0.13.19 (Linux) a card declaring ``read_roots`` switched Landlock to a read
allow-list that omitted the canonical repository's ``.aiworkhub/config``.  The
worker-side MCP then read ``features.json`` through ``feature_settings.load``:
``exists()`` (an unmediated stat) passed, the open failed with EACCES and the
loader misreported it as ``feature_settings_invalid_json:PermissionError``, so
every Source Graph call failed.

The allow-list now grants exactly the worker-read config files, file by file
and read-only, with ``deny_read`` precedence; and an OS-level read failure is
``feature_settings_unreadable:<ExcType>``.  Every test here is a pure
ruleset-construction or loader test and runs on every OS.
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
from aiworkhub.source_graph import IGNORE_CONFIG_RELATIVE_PATH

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
    """A hosted repo with its config, a linked worktree and a card read root."""
    repo = tmp_path / "repo"
    gitdir = repo / ".git" / "worktrees" / "wt"
    _write(gitdir / "commondir", "../..\n")
    _write(gitdir / "HEAD", "0123456789abcdef\n")
    worktree = tmp_path / "wt"
    _write(worktree / ".git", f"gitdir: {gitdir}\n")
    config = repo / ".aiworkhub" / "config"
    return SimpleNamespace(
        repo=repo,
        worktree=worktree,
        worker_temp=repo / ".aiworkhub" / "temp" / "worker" / "rid",
        request_home=tmp_path / "request" / "home",
        card=tmp_path / "card",
        card_file=_write(tmp_path / "card" / "ok.csv", "1"),
        worktree_file=_write(worktree / "mod.py", "print(1)\n"),
        features=_write(repo / feature_settings.SETTINGS_RELATIVE_PATH, "{}"),
        source_graph=_write(repo / IGNORE_CONFIG_RELATIVE_PATH, "{}"),
        other_config=_write(config / "model_settings.json", "{}"),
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


# --- half 1: the Landlock allow-list grants the worker-read config files ----


def test_allow_set_grants_worker_config_files_file_granular(tmp_path, account_home):
    lay = _layout(tmp_path)
    allow = _allow(lay)
    assert _real(lay.features) in allow
    assert _real(lay.source_graph) in allow
    # Never the tree, the config directory, a sibling config or the repo root.
    for broader in (lay.repo, lay.repo / ".aiworkhub", lay.repo / ".aiworkhub" / "config"):
        assert _real(broader) not in allow, broader
    assert _real(lay.other_config) not in allow


def test_ruleset_grants_config_read_file_only_and_nothing_else_of_the_repo(
    tmp_path, account_home, monkeypatch
):
    lay = _layout(tmp_path)
    rules = _launch_rules(lay, tmp_path, monkeypatch)
    for config in (lay.features, lay.source_graph):
        hits = _covering(config, rules, READ_FILE)
        assert hits == [(_real(config), READ_FILE)], (config, hits)
    for hidden in (lay.other_config, lay.runtime_file, lay.checkout_file):
        assert not _covering(hidden, rules, READ_FILE), hidden
    for directory in (lay.repo, lay.repo / ".aiworkhub", lay.repo / ".aiworkhub" / "config"):
        assert not _covering(directory, rules, READ_DIR), directory
    # The existing grants are untouched.
    assert _covering(lay.worktree_file, rules, READ_FILE)
    assert _covering(lay.card_file, rules, READ_FILE)


@pytest.mark.parametrize(
    "glob, denied",
    [
        ("features.json", ("features",)),
        (".aiworkhub/config/source_graph.json", ("source_graph",)),
        (".aiworkhub/config", ("features", "source_graph")),
        (".aiworkhub/**", ("features", "source_graph")),
    ],
)
def test_deny_read_wins_over_the_config_grant(tmp_path, account_home, monkeypatch, glob, denied):
    lay = _layout(tmp_path)
    allow = _allow(lay, deny_read=[glob])
    rules = _launch_rules(lay, tmp_path, monkeypatch, deny_read=[glob])
    for name in ("features", "source_graph"):
        path = getattr(lay, name)
        if name in denied:
            assert _real(path) not in allow, (glob, name)
            assert not _covering(path, rules, READ_FILE), (glob, name)
        else:
            assert _real(path) in allow, (glob, name)
            assert _covering(path, rules, READ_FILE), (glob, name)


def test_missing_config_is_not_granted(tmp_path, account_home):
    lay = _layout(tmp_path)
    lay.source_graph.unlink()
    allow = _allow(lay)
    assert _real(lay.features) in allow
    assert _real(lay.source_graph) not in allow


def test_symlinked_config_is_never_granted(tmp_path, account_home):
    lay = _layout(tmp_path)
    outside = _write(tmp_path / "outside" / "features.json", "{}")
    lay.features.unlink()
    try:
        lay.features.symlink_to(outside)
    except (OSError, NotImplementedError) as exc:
        pytest.skip(f"symlink creation unavailable: {type(exc).__name__}")
    allow = _allow(lay)
    assert _real(outside) not in allow
    assert str(lay.features) not in allow


# --- half 2: feature_settings.load names an unreadable file as unreadable --


def _settings_document() -> dict:
    return {
        "schema_id": feature_settings.SCHEMA_ID,
        "revision": 1,
        "features": dict(feature_settings.DEFAULT_FEATURES),
        "updated_at": "",
    }


def test_load_reports_permission_error_as_unreadable(tmp_path, monkeypatch):
    path = feature_settings.settings_path(tmp_path)
    _write(path, json.dumps(_settings_document()))
    original_bytes = Path.read_bytes
    original_text = Path.read_text

    def refuse_bytes(self, *args, **kwargs):
        if Path(self) == path:
            raise PermissionError(13, "Permission denied", str(self))
        return original_bytes(self, *args, **kwargs)

    def refuse_text(self, *args, **kwargs):
        if Path(self) == path:
            raise PermissionError(13, "Permission denied", str(self))
        return original_text(self, *args, **kwargs)

    # The sandbox denies chmod, so the EACCES a Landlock allow-list produces is
    # simulated at the read itself (exists() and lstat() still succeed).
    monkeypatch.setattr(Path, "read_bytes", refuse_bytes)
    monkeypatch.setattr(Path, "read_text", refuse_text)
    with pytest.raises(feature_settings.FeatureSettingsError) as caught:
        feature_settings.load(tmp_path)
    assert str(caught.value) == "feature_settings_unreadable:PermissionError"


@pytest.mark.parametrize(
    "payload, cause",
    [
        (b"\xff\xfe\x00{", "UnicodeDecodeError"),
        (b"{not json", "JSONDecodeError"),
    ],
)
def test_load_reports_invalid_json_only_for_bad_bytes(tmp_path, payload, cause):
    path = feature_settings.settings_path(tmp_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(payload)
    with pytest.raises(feature_settings.FeatureSettingsError) as caught:
        feature_settings.load(tmp_path)
    assert str(caught.value) == f"feature_settings_invalid_json:{cause}"


def test_load_reads_a_valid_file(tmp_path):
    path = feature_settings.settings_path(tmp_path)
    _write(path, json.dumps(_settings_document()))
    loaded = feature_settings.load(tmp_path)
    assert loaded["configured"] is True
    assert loaded["revision"] == 1
