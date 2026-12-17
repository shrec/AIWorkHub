"""NF-2026-02768: opencode AppContainer temp/state dirs stay inside the grant.

opencode_cli exited at startup with EPERM lstat on an ungranted AppContainer
profile directory.  Kilo (an opencode fork with the same XDG-based path
resolution) had the identical failure, fixed by the request-local XDG
redirect.  The redirect is now one opencode-family policy, so opencode gets
the same granted, pre-created per-run dirs under the isolated HOME.
"""

from __future__ import annotations

import os
from pathlib import Path

from aiworkhub import process_launcher, process_launcher_ext3, runtime_adapters
from aiworkhub.windows_appcontainer import request_scoped_grants

_XDG_KEYS = (
    "XDG_DATA_HOME",
    "XDG_CONFIG_HOME",
    "XDG_CACHE_HOME",
    "XDG_STATE_HOME",
)


def _grant_key(path: str) -> str:
    return os.path.normcase(os.path.normpath(path))


def _request_home(repo: Path, request_id: str) -> tuple[Path, Path]:
    request = repo / ".aiworkhub" / "runtime" / "worktrees" / request_id
    home = request / "home"
    worktree = request / "worktree"
    home.mkdir(parents=True)
    worktree.mkdir()
    return home, worktree


def test_opencode_appcontainer_temp_and_xdg_dirs_are_granted_per_run_paths(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    home, worktree = _request_home(repo, "req-nf02768")

    env = process_launcher.worker_launch_env(
        runtime_adapters.OPENCODE_CLI_ADAPTER,
        repo=repo,
        request_id="req-nf02768",
        home=home,
        sandbox_backend="windows_appcontainer",
    )

    home_root = home.resolve()
    temp_keys = (*runtime_adapters.WORKER_TEMP_ENV_VARS, "BUN_TMPDIR")
    for key in ("TEMP", "TMP", "TMPDIR", "BUN_TMPDIR"):
        assert key in temp_keys, key
    grants = request_scoped_grants(env, str(worktree))
    modify = {
        _grant_key(grant.path) for grant in grants if grant.access == "modify"
    }
    for key in (*temp_keys, *_XDG_KEYS):
        path = Path(env[key])
        assert path.is_dir(), key
        assert path == path.resolve(), key
        assert home_root in path.parents, key
        assert repo.resolve() in path.parents, key
        assert "AC" not in path.relative_to(home_root).parts, key
        assert _grant_key(str(path)) in modify, key


def test_opencode_and_kilo_share_one_xdg_redirect_policy(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    home, _worktree = _request_home(repo, "req-family")

    family = process_launcher_ext3.OPENCODE_FAMILY_XDG_ADAPTERS
    assert runtime_adapters.OPENCODE_CLI_ADAPTER in family
    assert runtime_adapters.GROK_KILO_ADAPTER in family
    envs = [
        process_launcher.worker_launch_env(
            adapter_id,
            repo=repo,
            request_id=f"req-family-{index}",
            home=home,
            sandbox_backend="windows_appcontainer",
        )
        for index, adapter_id in enumerate(sorted(family))
    ]
    for key in _XDG_KEYS:
        assert len({env[key] for env in envs}) == 1, key
    assert process_launcher_ext3.appcontainer_xdg_env("claude_cli", home) == {}


def test_non_appcontainer_opencode_launch_env_is_unchanged(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    home = tmp_path / "plain-home"

    env = process_launcher.worker_launch_env(
        runtime_adapters.OPENCODE_CLI_ADAPTER,
        repo=repo,
        request_id="req-nf02768-plain",
        home=home,
        sandbox_backend=None,
    )
    assert not any(key.startswith("XDG_") for key in env)
    assert "BUN_TMPDIR" not in env
    assert not (home / ".local").exists()
    assert not (home / ".cache").exists()
