"""NF-2026-03047: Windows AppContainer workers must be able to read read_roots.

Measured on Windows claude_cli: a card whose read_root was a gitignored
``.scratch`` directory inside the repository launched, but the provider could
not open a single file through the host path (the ancestors between the
repository root and the root carry no ACE for the container SID, and the
canonical repository is a private path for the worker tools).  The read
surface was announced as enforced while the input was unreadable.

Now, on the ``windows_appcontainer`` backend only, every file beneath an
in-repository root is seeded into the worktree through the read_first seed
path (bounded by file and byte caps), the prompt names the worktree-relative
directories, and anything that cannot be seeded refuses the launch with a
typed ``read_roots_windows_unreadable:<cause>`` reason before any provider
call.  Landlock and bubblewrap are untouched.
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

from aiworkhub import card_read_roots, linux_read_roots, worker_workspace  # noqa: E402
from aiworkhub.card_read_roots import (  # noqa: E402
    READ_ROOT_SEED_KEY,
    READ_ROOT_SEED_REFUSAL,
    SEEDED_READ_ROOT_BACKEND,
    plan_read_root_seed,
    read_root_seed_paths,
)
from aiworkhub.worker_workspace_validation_authority import (  # noqa: E402
    _declared_workspace_seed_closure,
)

OWNER_CAP = 16 * 1024
ROOT = ".scratch/nf03047"
FILES = {
    f"{ROOT}/input.md": "# measured input\n",
    f"{ROOT}/sub/data.json": '{"rows": 16}\n',
}


def _git(repo: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", *args], cwd=repo, check=False, capture_output=True, text=True
    )
    assert result.returncode == 0, f"git {args[0]} failed: {result.stderr[-400:]}"
    return result.stdout


def _write_inputs(repo: Path) -> None:
    for relative, text in FILES.items():
        target = repo / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8", newline="\n")


def _plain_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    (repo / "src").mkdir(parents=True)
    (repo / "src" / "app.py").write_text("VALUE = 1\n", encoding="utf-8", newline="\n")
    _write_inputs(repo)
    return repo


def _require_git_cwd(tmp_path: Path) -> None:
    """Capability probe: git must resolve its own working directory here.

    Inside a Windows AppContainer validation sandbox git refuses with
    ``unable to get current working directory`` (the same ancestor ACL this
    card is about); that environment is skipped by name, anything else fails.
    """
    probe = tmp_path / "git_probe"
    probe.mkdir()
    result = subprocess.run(
        ["git", "init", "-q"], cwd=probe, check=False, capture_output=True, text=True
    )
    if result.returncode != 0 and "unable to get current working directory" in result.stderr:
        pytest.skip("git_cwd_unresolvable_in_sandbox: " + result.stderr.strip()[:200])
    assert result.returncode == 0, result.stderr[-400:]


def _repo(tmp_path: Path) -> Path:
    _require_git_cwd(tmp_path)
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "a@b.c")
    _git(repo, "config", "user.name", "tester")
    (repo / "src").mkdir()
    (repo / "src" / "app.py").write_text("VALUE = 1\n", encoding="utf-8", newline="\n")
    (repo / ".gitignore").write_text(
        ".aiworkhub/runtime/\n.scratch/\n", encoding="utf-8", newline="\n"
    )
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "initial")
    _write_inputs(repo)
    assert ".scratch" not in _git(repo, "status", "--porcelain", "--untracked-files=all")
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


def _refusal(exc: pytest.ExceptionInfo[ValueError]) -> str:
    prefix, cause, _detail = str(exc.value).split(":", 2)
    assert prefix == READ_ROOT_SEED_REFUSAL
    return cause


def _dir_with(path: Path, files: dict[str, str]) -> Path:
    for name, text in files.items():
        target = path / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8", newline="\n")
    path.mkdir(parents=True, exist_ok=True)
    return path


def _plan(repo: Path, root: str) -> tuple[list[str], str]:
    return plan_read_root_seed(
        SEEDED_READ_ROOT_BACKEND,
        [root],
        repo_root=repo,
        owner_prompt="owner text",
        owner_prompt_cap=OWNER_CAP,
    )


def test_windows_read_root_inside_repo_enters_the_seed_closure(tmp_path):
    """The measured case, without git: a ``.scratch`` root on AppContainer."""
    repo = _plain_repo(tmp_path)
    root = str(repo / ".scratch" / "nf03047")
    allowed = ("src/app.py",)

    # Before the fix the AppContainer backend was accepted as enforcing and no
    # read_root file entered the worktree seed: the worker had only the host path.
    assert linux_read_roots.check_backend(
        SEEDED_READ_ROOT_BACKEND, read_roots=[root], deny_read=[]
    ) is None
    bare, _support, _seeded = _declared_workspace_seed_closure(
        repo, _card(read_roots=[root]), allowed
    )
    assert not set(FILES) & set(bare)

    seed, owner = _plan(repo, root)
    assert seed == sorted(FILES)
    assert owner.startswith("owner text\n\n")
    assert f"-> {ROOT}/ (2 files)" in owner
    live, _support, _seeded = _declared_workspace_seed_closure(
        repo, _card(read_roots=[root], **{READ_ROOT_SEED_KEY: seed}), allowed
    )
    assert set(FILES) <= set(live)


def test_windows_read_root_files_are_in_the_worktree_and_not_candidate_delta(
    tmp_path, workspaces
):
    """End to end through ``create_workspace`` (needs a git that resolves its cwd)."""
    repo = _repo(tmp_path)
    root = str(repo / ".scratch" / "nf03047")
    bare = _create(repo, "req-nf03047-bare", _card(read_roots=[root]), workspaces)
    assert not (bare.path / f"{ROOT}/input.md").exists()

    seed, _owner = _plan(repo, root)
    workspace = _create(
        repo,
        "req-nf03047-seeded",
        _card(read_roots=[root], **{READ_ROOT_SEED_KEY: seed}),
        workspaces,
    )
    for relative, text in FILES.items():
        assert (workspace.path / relative).read_bytes().decode("utf-8") == text
    # Seeded inputs are baseline, never candidate delta or a scope failure.
    assert worker_workspace.changed_paths(workspace) == []


@pytest.mark.parametrize("backend", ["landlock", "bubblewrap", "none", ""])
def test_other_backends_are_a_no_op(tmp_path, backend):
    missing = str(tmp_path / "never_walked")
    assert plan_read_root_seed(
        backend,
        [missing],
        repo_root=tmp_path,
        owner_prompt="  keep me  ",
        owner_prompt_cap=1,
    ) == ([], "  keep me  ")


def test_no_read_roots_is_a_no_op_on_appcontainer(tmp_path):
    assert plan_read_root_seed(
        SEEDED_READ_ROOT_BACKEND,
        [],
        repo_root=tmp_path,
        owner_prompt="owner",
        owner_prompt_cap=OWNER_CAP,
    ) == ([], "owner")


def test_the_repository_root_itself_refuses_the_launch(tmp_path):
    # NF-2026-03164: a root outside the repository is now staged (see
    # test_windows_read_roots_outside_nf03164.py); the repository root is not.
    repo = _dir_with(tmp_path / "repo", {"a.txt": "a"})
    with pytest.raises(ValueError) as exc:
        plan_read_root_seed(
            SEEDED_READ_ROOT_BACKEND,
            [str(repo)],
            repo_root=repo,
            owner_prompt="",
            owner_prompt_cap=OWNER_CAP,
            request_id="req-nf03047-repo",
        )
    assert _refusal(exc) == "outside_repository"
    assert not (repo / ".scratch").exists()


def test_file_cap_refuses_past_the_limit(tmp_path):
    root = _dir_with(tmp_path / "data", {"a": "1", "b": "2", "c": "3"})
    assert read_root_seed_paths([str(root)], repo_root=tmp_path, max_files=3) == [
        "data/a",
        "data/b",
        "data/c",
    ]
    with pytest.raises(ValueError) as exc:
        read_root_seed_paths([str(root)], repo_root=tmp_path, max_files=2)
    assert _refusal(exc) == "file_limit"
    assert str(exc.value).endswith(":3>2")


def test_byte_cap_refuses_past_the_limit(tmp_path):
    root = _dir_with(tmp_path / "data", {"a": "x" * 10, "b": "y" * 10})
    assert len(read_root_seed_paths([str(root)], repo_root=tmp_path, max_bytes=20)) == 2
    with pytest.raises(ValueError) as exc:
        read_root_seed_paths([str(root)], repo_root=tmp_path, max_bytes=19)
    assert _refusal(exc) == "byte_limit"


def test_default_caps_are_bounded():
    assert 0 < card_read_roots.MAX_SEEDED_READ_ROOT_FILES <= 4096
    assert 0 < card_read_roots.MAX_SEEDED_READ_ROOT_BYTES <= 256 * 1024 * 1024


def test_owner_prompt_cap_refuses_an_oversized_note(tmp_path):
    root = _dir_with(tmp_path / "data", {"a": "1"})
    with pytest.raises(ValueError) as exc:
        plan_read_root_seed(
            SEEDED_READ_ROOT_BACKEND,
            [str(root)],
            repo_root=tmp_path,
            owner_prompt="x" * 100,
            owner_prompt_cap=120,
        )
    assert _refusal(exc) == "owner_prompt_limit"


@pytest.mark.parametrize("name", [".git", ".AIWorkHub"])
def test_forbidden_component_beneath_a_root_refuses(tmp_path, name):
    root = _dir_with(tmp_path / "data", {f"{name}/config": "secret"})
    with pytest.raises(ValueError) as exc:
        read_root_seed_paths([str(root)], repo_root=tmp_path)
    assert _refusal(exc) == "forbidden_component"


def test_glob_character_in_a_seeded_path_refuses(tmp_path):
    root = _dir_with(tmp_path / "data", {"a[1].txt": "1"})
    with pytest.raises(ValueError) as exc:
        read_root_seed_paths([str(root)], repo_root=tmp_path)
    assert _refusal(exc) == "glob_character_in_path"


def test_link_beneath_a_root_refuses(tmp_path):
    root = _dir_with(tmp_path / "data", {"a": "1"})
    elsewhere = _dir_with(tmp_path / "elsewhere", {"b": "2"})
    try:
        os.symlink(elsewhere, root / "link", target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("symlink creation not permitted here")
    with pytest.raises(ValueError) as exc:
        read_root_seed_paths([str(root)], repo_root=tmp_path)
    assert _refusal(exc) == "link_beneath_root"


def test_nested_roots_seed_each_file_once(tmp_path):
    root = _dir_with(tmp_path / "data", {"a": "1", "sub/b": "2"})
    assert read_root_seed_paths(
        [str(root), str(root / "sub")], repo_root=tmp_path
    ) == ["data/a", "data/sub/b"]
