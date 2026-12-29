"""NF-2026-01794: every git spawn runs with ``core.longpaths=true``.

The nested union validation sandbox pushes worktree paths past Windows
MAX_PATH, and Windows git defaults to ``core.longpaths=false`` ("Filename too
long"). ``_git_environment`` injects the setting through ``GIT_CONFIG_*`` after
scrubbing every inherited ``GIT_*`` variable.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from aiworkhub import worker_workspace


def test_git_environment_enables_core_longpaths(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("GIT_CONFIG_COUNT", raising=False)

    env = worker_workspace._git_environment()

    assert env["GIT_CONFIG_COUNT"] == "2"
    assert env["GIT_CONFIG_KEY_0"] == "core.longpaths"
    assert env["GIT_CONFIG_VALUE_0"] == "true"
    assert env["GIT_CONFIG_KEY_1"] == "checkout.workers"
    assert 1 <= int(env["GIT_CONFIG_VALUE_1"]) <= 8
    assert env["GIT_OPTIONAL_LOCKS"] == "0"
    assert env["GIT_TERMINAL_PROMPT"] == "0"


def test_git_environment_still_scrubs_inherited_git_variables(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("GIT_DIR", "/elsewhere/.git")
    monkeypatch.setenv("GIT_CONFIG_COUNT", "3")
    monkeypatch.setenv("GIT_CONFIG_KEY_2", "core.hooksPath")
    monkeypatch.setenv("GIT_CONFIG_VALUE_2", "/tmp/hooks")
    monkeypatch.setenv("AIWORKHUB_NF01794_KEEP", "kept")
    # NF-2026-02428: the ceiling is the one inherited GIT_* variable kept, so
    # the test pins it instead of depending on the runner's environment.
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", "/ceiling")

    env = worker_workspace._git_environment()

    assert "GIT_DIR" not in env
    assert env["GIT_CONFIG_COUNT"] == "2"
    assert "GIT_CONFIG_KEY_2" not in env
    assert "GIT_CONFIG_VALUE_2" not in env
    assert env["AIWORKHUB_NF01794_KEEP"] == "kept"
    assert env["GIT_CEILING_DIRECTORIES"] == "/ceiling"
    assert sorted(key for key in env if key.upper().startswith("GIT_")) == [
        "GIT_CEILING_DIRECTORIES",
        "GIT_CONFIG_COUNT",
        "GIT_CONFIG_KEY_0",
        "GIT_CONFIG_KEY_1",
        "GIT_CONFIG_VALUE_0",
        "GIT_CONFIG_VALUE_1",
        "GIT_OPTIONAL_LOCKS",
        "GIT_TERMINAL_PROMPT",
    ]


@pytest.mark.parametrize(
    ("cores", "expected"),
    [(None, 1), (1, 1), (4, 2), (64, 8)],
)
def test_checkout_workers_bounds(
    monkeypatch: pytest.MonkeyPatch, cores: int | None, expected: int
) -> None:
    monkeypatch.setattr(worker_workspace.os, "cpu_count", lambda: cores)

    assert worker_workspace._checkout_workers() == expected


def test_parallel_checkout_writes_committed_bytes_and_clean_status(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    git = ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid"]

    def run(argv: list[str], cwd: Path) -> str:
        result = worker_workspace._run(argv, cwd=cwd)
        assert result.returncode == 0, result.stderr
        return str(result.stdout)

    run(["git", "init", "-q"], repo)
    # A runner's global core.autocrlf=true would rewrite LF to CRLF on checkout;
    # the test compares committed bytes, so pin the repository (and its
    # worktrees) to byte-exact checkout.
    run(["git", "config", "core.autocrlf", "false"], repo)
    run(["git", "config", "core.safecrlf", "false"], repo)
    expected = {}
    for index in range(150):
        name = f"d{index % 5}/f{index}.txt"
        (repo / name).parent.mkdir(exist_ok=True)
        data = f"content {index}\n" * 3
        (repo / name).write_bytes(data.encode())
        expected[name] = data.encode()
    run(["git", "add", "-A"], repo)
    run([*git, "commit", "-q", "-m", "seed"], repo)

    wt = tmp_path / "wt"
    run(["git", "worktree", "add", "--detach", "--no-checkout", str(wt)], repo)
    run(["git", "read-tree", "-mu", "HEAD"], wt)

    for name, data in expected.items():
        assert (wt / name).read_bytes() == data
    assert run(["git", "status", "--porcelain"], wt) == ""
