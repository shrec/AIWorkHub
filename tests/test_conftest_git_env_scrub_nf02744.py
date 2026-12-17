"""NF-2026-02744: tests/conftest.py drops inherited GIT_DIR and friends.

Every repository here is a throwaway one under ``tmp_path``.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from aiworkhub.sdlc_attribution import GIT_ENV_BLOCKLIST, GIT_TIMEOUT_SECONDS

_ROOT = Path(__file__).resolve().parents[1]
_CONFTEST = _ROOT / "tests" / "conftest.py"

# argv: mode ("scrub" loads the conftest, "control" does not), conftest, empty dir, git.
_CHILD = """
import importlib.util, json, os, subprocess, sys
from aiworkhub import sdlc_attribution

mode, conftest, empty, git = sys.argv[1:]
same_tuple = None
if mode == "scrub":
    spec = importlib.util.spec_from_file_location("_nf02744_conftest", conftest)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    same_tuple = module.GIT_ENV_BLOCKLIST is sdlc_attribution.GIT_ENV_BLOCKLIST
left = [n for n in sdlc_attribution.GIT_ENV_BLOCKLIST if n in os.environ]
subprocess.run(
    [git, "init", "-q"], cwd=empty, check=True,
    timeout=sdlc_attribution.GIT_TIMEOUT_SECONDS,
)
print(json.dumps({"left": left, "same_tuple": same_tuple}))
"""


def _clean_env() -> dict[str, str]:
    return {k: v for k, v in os.environ.items() if k not in GIT_ENV_BLOCKLIST}


def _run(
    argv: list[str], env: dict[str, str], cwd: Path,
    timeout: float = GIT_TIMEOUT_SECONDS,
) -> str:
    done = subprocess.run(
        argv, env=env, cwd=cwd, capture_output=True, text=True, timeout=timeout,
    )
    assert done.returncode == 0, f"{argv}: {done.stderr}"
    return done.stdout.strip()


def _throwaway(base: Path, git: str) -> tuple[Path, Path]:
    """A new repository plus a linked worktree; returns (repo, worktree git dir)."""

    repo = base / "repo"
    repo.mkdir(parents=True)
    env = _clean_env()
    _run([git, "init", "-q"], env, repo)
    _run(
        [git, "-c", "user.name=t", "-c", "user.email=t@example.invalid",
         "-c", "commit.gpgsign=false", "commit", "-q", "--allow-empty", "-m", "init"],
        env, repo,
    )
    _run([git, "worktree", "add", "-q", "--detach", str(base / "wt")], env, repo)
    git_dir = repo / ".git" / "worktrees" / "wt"
    assert git_dir.is_dir()
    assert _core_bare(repo, git) == "false"
    return repo, git_dir


def _core_bare(repo: Path, git: str) -> str:
    return _run([git, "-C", str(repo), "config", "--get", "core.bare"], _clean_env(), repo)


def _child(mode: str, base: Path, git: str, inherited: dict[str, str]) -> dict:
    empty = base / "empty"
    empty.mkdir()
    env = _clean_env()
    env["PYTHONPATH"] = os.pathsep.join(
        p for p in (str(_ROOT / "src"), env.get("PYTHONPATH", "")) if p
    )
    env.update(inherited)
    out = _run(
        [sys.executable, "-c", _CHILD, mode, str(_CONFTEST), str(empty), git],
        env, base, timeout=2 * GIT_TIMEOUT_SECONDS,  # outlives the child's git
    )
    return json.loads(out.splitlines()[-1])


@pytest.fixture
def git() -> str:
    found = shutil.which("git")
    assert found, "git executable not found on PATH"
    return found


@pytest.mark.parametrize(("mode", "bare"), [("scrub", "false"), ("control", "true")])
def test_git_init_under_inherited_git_dir(tmp_path: Path, git: str, mode: str, bare: str) -> None:
    # "control" proves the hazard is real here, so "scrub" cannot pass vacuously.
    repo, git_dir = _throwaway(tmp_path, git)

    _child(mode, tmp_path, git, {"GIT_DIR": str(git_dir)})

    assert _core_bare(repo, git) == bare
    assert (tmp_path / "empty" / ".git").is_dir() is (mode == "scrub")


def test_scrub_removes_every_blocklisted_name(tmp_path: Path, git: str) -> None:
    _, git_dir = _throwaway(tmp_path, git)
    inherited = {name: str(tmp_path / name.lower()) for name in GIT_ENV_BLOCKLIST}
    inherited["GIT_DIR"] = str(git_dir)

    seen = _child("scrub", tmp_path, git, inherited)

    assert seen == {"left": [], "same_tuple": True}
