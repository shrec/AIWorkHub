"""NF-2026-03088: installed node_modules/vendor linked read-only into card trees.

Real junctions (Windows) or symlinks (POSIX) and real deletions: nothing here
mocks ``rmtree``.  Tests that plan links through git use real repositories.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

_SRC = Path(__file__).resolve().parents[1] / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from aiworkhub import (  # noqa: E402
    dependency_trees,
    host_validation_stage,
    runtime_temp,
    worker_workspace,
)
from aiworkhub.validation_interpreter_binds import dependency_tree_binds  # noqa: E402
from aiworkhub.windows_appcontainer import current_process_is_appcontainer  # noqa: E402

_GIT_IDENTITY = ("-c", "user.email=nf03088@example.invalid", "-c", "user.name=nf03088", "-c", "commit.gpgsign=false")

# Inside the AppContainer validation lane git cannot resolve its own cwd
# ("unable to get current working directory: Permission denied"), so tests
# whose links are planned through git run on a host or any POSIX runner; the
# rest build the same links and records directly and run everywhere.
requires_git = pytest.mark.skipif(
    current_process_is_appcontainer(),
    reason="validation_unsupported_in_sandbox: git cannot resolve its cwd in the AppContainer lane",
)


def _git(cwd: Path, *args: str) -> None:
    result = subprocess.run(["git", *_GIT_IDENTITY, *args], cwd=cwd, capture_output=True, text=True)
    assert result.returncode == 0, f"git {args[0]} exit {result.returncode}: {result.stderr.strip()[-400:]}"


def _commit(repo: Path, *paths: str) -> None:
    _git(repo, "init", "-q")
    _git(repo, "add", *paths)
    _git(repo, "commit", "-q", "-m", "init")


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _web_package(root: Path) -> None:
    _write(root / "web" / "package.json", json.dumps({"name": "web", "devDependencies": {"left-pad": "1.3.0"}}))
    _write(
        root / "web" / "package-lock.json",
        json.dumps({"lockfileVersion": 3, "packages": {"": {"name": "web"}, "node_modules/left-pad": {"version": "1.3.0"}}}),
    )


def _canonical(tmp_path: Path, *, git: bool = False) -> Path:
    """A repository with web/package.json and an installed, ignored node_modules."""
    repo = tmp_path / "canon"
    repo.mkdir()
    _write(repo / ".gitignore", "node_modules/\nvendor/\n")
    _web_package(repo)
    if git:
        _commit(repo, ".gitignore", "web/package.json", "web/package-lock.json")
    _write(repo / "web" / "node_modules" / "left-pad" / "index.js", "module.exports = 1;\n")
    _write(repo / "web" / "node_modules" / ".package-lock.json", "{}")
    return repo


def _marker(repo: Path) -> Path:
    return repo / "web" / "node_modules" / "left-pad" / "index.js"


def _tree(tmp_path: Path, name: str = "req") -> Path:
    """``create_workspace``'s shape: <root>/<request>/{worktree,home}; tracked files only."""
    tree = tmp_path / "rt" / name / "worktree"
    _web_package(tree)
    (tree.parent / "home").mkdir()
    return tree


def _git_tree(tmp_path: Path, repo: Path, name: str = "req") -> Path:
    tree = tmp_path / "rt" / name / "worktree"
    tree.parent.mkdir(parents=True)
    _git(repo, "worktree", "add", "-q", "--detach", str(tree))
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


def _assert_canonical_intact(repo: Path) -> None:
    assert (repo / "web" / "node_modules").is_dir()
    assert not dependency_trees.is_link(repo / "web" / "node_modules")
    assert _marker(repo).read_text(encoding="utf-8") == "module.exports = 1;\n"


def _assert_resolves_to_canonical(repo: Path, link: Path) -> None:
    assert dependency_trees.is_link(link)
    assert os.path.normcase(os.path.realpath(link)) == os.path.normcase(
        os.path.realpath(repo / "web" / "node_modules")
    )
    assert (link / "left-pad" / "index.js").is_file()


def _recorded_link(repo: Path, tree: Path) -> Path:
    """The state ``link`` leaves, built directly: a real link plus its record."""
    canonical = str((repo / "web" / "node_modules").resolve())
    _record(tree, repo, [{"path": "web/node_modules", "target": canonical}], [canonical])
    link = tree / "web" / "node_modules"
    dependency_trees._make_link(canonical, link, tree.resolve())
    _assert_resolves_to_canonical(repo, link)
    return link


def _linked(repo: Path, tree: Path) -> Path:
    result = dependency_trees.link(repo, tree, ["npm --prefix web test -- x"])
    assert result["status"] == "linked", result
    link = tree / "web" / "node_modules"
    _assert_resolves_to_canonical(repo, link)
    return link


# ------------------------------------------------------------- deletion guard


def _delete_with_scratch_dir(tree: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(host_validation_stage.tempfile, "mkdtemp", lambda **_kw: str(tree))
    row: dict = {}
    with host_validation_stage._scratch_dir(row):
        pass
    assert "scratch_cleanup_error" not in row


_ENTRY_POINTS = {
    "rmtree_workspace_owned_tree": lambda tree, _mp: worker_workspace._rmtree_workspace_owned(tree),
    "rmtree_workspace_owned_request": lambda tree, _mp: worker_workspace._rmtree_workspace_owned(tree.parent),
    "runtime_temp": lambda tree, _mp: runtime_temp._rmtree_clearing_readonly(tree),
    "host_stage_scratch_root": lambda tree, _mp: dependency_trees.rmtree_after_unlink(tree),
    "host_stage_scratch_dir": _delete_with_scratch_dir,
}


@pytest.mark.parametrize("entry_point", sorted(_ENTRY_POINTS))
def test_every_deletion_entry_point_keeps_the_canonical_tree(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, entry_point: str
) -> None:
    repo = _canonical(tmp_path)
    tree = _tree(tmp_path)
    _recorded_link(repo, tree)

    _ENTRY_POINTS[entry_point](tree, monkeypatch)

    assert not os.path.lexists(tree)
    _assert_canonical_intact(repo)


def test_a_quarantine_batch_of_request_dirs_is_unlinked_first(tmp_path: Path) -> None:
    """storage_retention purges a batch that holds whole request directories."""
    repo = _canonical(tmp_path)
    tree = _tree(tmp_path)
    _recorded_link(repo, tree)

    assert dependency_trees.unlink(tree.parent.parent) == 1
    worker_workspace._rmtree_workspace_owned(tree.parent.parent)

    assert not os.path.lexists(tree)
    _assert_canonical_intact(repo)


@requires_git
def test_link_resolves_to_the_canonical_directory_and_deletion_keeps_it(tmp_path: Path) -> None:
    repo = _canonical(tmp_path, git=True)
    tree = _tree(tmp_path)
    _linked(repo, tree)

    worker_workspace._rmtree_workspace_owned(tree.parent)

    assert not os.path.lexists(tree)
    _assert_canonical_intact(repo)


@requires_git
def test_cleanup_workspace_of_a_real_worktree_keeps_the_canonical_tree(tmp_path: Path) -> None:
    """The path host_job and host_validation_stage take: cleanup_workspace."""
    repo = _canonical(tmp_path, git=True)
    tree = _git_tree(tmp_path, repo)
    _linked(repo, tree)

    worker_workspace.cleanup_workspace(repo, tree, tree.parent / "home")

    assert not os.path.lexists(tree)
    _assert_canonical_intact(repo)


def test_a_link_that_cannot_be_removed_keeps_the_tree(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _canonical(tmp_path)
    tree = _tree(tmp_path)
    link = _recorded_link(repo, tree)

    def refuse(_path: Path) -> None:
        raise PermissionError("held")

    monkeypatch.setattr(dependency_trees, "_remove_link", refuse)
    with pytest.raises(
        worker_workspace.WorkspaceError,
        match="dependency_tree_unlink_failed:web/node_modules:PermissionError",
    ):
        worker_workspace._rmtree_workspace_owned(tree.parent)
    with pytest.raises(dependency_trees.DependencyTreeError, match="dependency_tree_unlink_failed"):
        runtime_temp._rmtree_clearing_readonly(tree)
    dependency_trees.rmtree_after_unlink(tree)

    assert dependency_trees.is_link(link)
    assert (tree / "web" / "package.json").is_file()
    _assert_canonical_intact(repo)


def test_a_tampered_record_cannot_steer_removal_or_hide_content(tmp_path: Path) -> None:
    """The record sits in a writable home: its tree is its sibling, and only
    dependency paths count, whatever the payload claims."""
    repo = _canonical(tmp_path)
    tree = _tree(tmp_path)
    (tree / "fixtures").mkdir()
    fixture_link = tree / "tests_fixture"
    dependency_trees._make_link(str((tree / "fixtures").resolve()), fixture_link, tree.resolve())
    outside = tmp_path / "elsewhere" / "worktree"
    _write(outside / "web" / "keep.txt", "keep\n")
    canonical = str((repo / "web" / "node_modules").resolve())
    dependency_trees._make_link(canonical, outside / "web" / "node_modules")
    _record(
        tree, repo,
        [{"path": "tests_fixture", "target": str((tree / "fixtures").resolve())}],
        [canonical],
    )

    assert dependency_trees.drop_links(tree, {"tests_fixture", "tests_fixture/a.py"}) == {
        "tests_fixture", "tests_fixture/a.py",
    }

    payload = json.loads(dependency_trees.record_path(tree).read_text(encoding="utf-8"))
    payload["tree"] = str(outside.resolve())
    payload["links"] = [{"path": "web/node_modules", "target": canonical}]
    dependency_trees.record_path(tree).write_text(json.dumps(payload), encoding="utf-8")
    dependency_trees.unlink(tree)

    assert dependency_trees.is_link(outside / "web" / "node_modules")  # outside the root: untouched
    assert dependency_trees.is_link(fixture_link)  # not a dependency path: never removed by unlink
    _assert_canonical_intact(repo)


# ------------------------------------------------------------- command guard


@pytest.mark.parametrize(
    "command", ["npm ci", "npm install", "pnpm add left-pad", "yarn install", "composer update"]
)
def test_a_command_that_may_reinstall_makes_no_link(tmp_path: Path, command: str) -> None:
    repo = _canonical(tmp_path)
    tree = _tree(tmp_path)

    result = dependency_trees.link(repo, tree, ["npm --prefix web test", command])

    assert result["status"] == "skipped"
    assert result["reason"] == "package_manager_mutation"
    assert not os.path.lexists(tree / "web" / "node_modules")
    assert not dependency_trees.record_path(tree).exists()


def test_the_command_guard_reads_every_package_manager_verb() -> None:
    guard = dependency_trees.mutating_command
    assert guard(["npm --prefix web test -- x"]) == ""
    assert guard(["npm run build", "pnpm --dir web exec jest", "yarn test", "composer run-script t"]) == ""
    assert guard([r"C:\Program Files\nodejs\npm.cmd test"]) == ""
    assert guard(["cd web && npm ci"]) == "cd web && npm ci"
    assert guard(["yarn"]) == "yarn"
    assert guard([r"C:\Program Files\nodejs\npm.cmd install"]) != ""
    assert dependency_trees.link(Path("."), Path("."), None)["reason"] == "commands_unknown"


@pytest.mark.parametrize(
    "command",
    [
        'sh -c "npm ci"',
        "bash -lc 'cd web && yarn install'",
        'cmd /c "npm install"',
        """sh -c 'bash -c "npm ci"'""",
        'sh -c "npm ci && ls web/yarn" test',
        "cd web;npm ci",
        "cd web&&npm ci",
        "echo $(npm ci)",
        "npm test; yarn",
        "npm exec -- npm ci",
        "yarn\ntest",
    ],
)
def test_a_reinstall_inside_shell_text_is_seen(command: str) -> None:
    assert dependency_trees.mutating_command([command]) == command


@pytest.mark.parametrize(
    "command",
    [
        'sh -c "cd web && npm test"',
        "cd web;npm test",
        '"C:\\Program Files\\nodejs\\npm.cmd" test',
        "python -m pytest -q -k 'a and not b'",
        "npm --prefix web test -- 'a (b)'",
    ],
)
def test_read_only_shell_text_keeps_the_link(command: str) -> None:
    assert dependency_trees.mutating_command([command]) == ""


def test_a_host_command_that_may_reinstall_makes_no_link(tmp_path: Path) -> None:
    """Host lane commands run unsandboxed: ``npm ci`` through the link would empty the canonical install."""
    repo = _canonical(tmp_path)
    tree = _tree(tmp_path)
    card = {"validation": ["npm --prefix web test"], "host_commands": [["npm", "--prefix", "web dir", "ci"]]}

    commands = dependency_trees.card_commands(card)

    assert commands == ["npm --prefix web test", "npm --prefix 'web dir' ci"]
    assert dependency_trees.link(repo, tree, commands)["reason"] == "package_manager_mutation"
    assert not os.path.lexists(tree / "web" / "node_modules")
    assert dependency_trees.card_commands({}) == []


def _outside_link(tmp_path: Path, repo: Path) -> Path:
    outside = tmp_path / "elsewhere"
    outside.mkdir()
    link = outside / "node_modules"
    dependency_trees._make_link(str((repo / "web" / "node_modules").resolve()), link)
    return link


@pytest.mark.parametrize("row", ["..\\..\\..\\elsewhere\\node_modules", "../../../elsewhere/node_modules"])
def test_a_tampered_row_cannot_climb_out_of_the_tree(tmp_path: Path, row: str) -> None:
    repo = _canonical(tmp_path)
    tree = _tree(tmp_path)
    outside = _outside_link(tmp_path, repo)
    (tmp_path / "elsewhere" / "empty").mkdir()
    _record(tree, repo, [{"path": row, "target": "x"}], [])
    path = dependency_trees.record_path(tree)
    payload = json.loads(path.read_text(encoding="utf-8"))
    payload["dirs"] = [row.replace("node_modules", "empty")]
    path.write_text(json.dumps(payload), encoding="utf-8")

    assert dependency_trees.unlink(tree) == 0

    assert dependency_trees.is_link(outside)
    assert (tmp_path / "elsewhere" / "empty").is_dir()


def test_a_tampered_row_cannot_pass_through_a_planted_link(tmp_path: Path) -> None:
    """``planted`` is a link in the tree; what lies behind it is not the tree's."""
    repo = _canonical(tmp_path)
    tree = _tree(tmp_path)
    outside = _outside_link(tmp_path, repo)
    dependency_trees._make_link(str(outside.parent), tree / "planted")
    _record(tree, repo, [{"path": "planted/node_modules", "target": "x"}], [])

    assert dependency_trees.unlink(tree) == 0

    assert dependency_trees.is_link(outside)
    _assert_canonical_intact(repo)


def _direct_plan(monkeypatch: pytest.MonkeyPatch, repo: Path) -> None:
    canonical = str((repo / "web" / "node_modules").resolve())
    monkeypatch.setattr(dependency_trees, "_tracked_manifests", lambda _repo: ["web/package.json"])
    monkeypatch.setattr(
        dependency_trees, "_plan",
        lambda *_args: (
            [{"path": "web/node_modules", "target": canonical}, {"path": "missing/node_modules", "target": canonical}],
            [], [canonical],
        ),
    )


def test_a_failed_link_is_rolled_back_and_named(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = _canonical(tmp_path)
    tree = _tree(tmp_path)
    _direct_plan(monkeypatch, repo)

    result = dependency_trees.link(repo, tree, ["npm --prefix web test"])

    assert result["status"] == "failed"
    assert result["reason"].startswith("dependency_tree_link_failed:")
    assert not os.path.lexists(tree / "web" / "node_modules")
    _assert_canonical_intact(repo)


def test_a_rollback_that_fails_is_named_and_keeps_the_record(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = _canonical(tmp_path)
    tree = _tree(tmp_path)
    _direct_plan(monkeypatch, repo)

    def refuse(_path: Path) -> None:
        raise PermissionError("held")

    with monkeypatch.context() as patched:
        patched.setattr(dependency_trees, "_remove_link", refuse)
        result = dependency_trees.link(repo, tree, ["npm --prefix web test"])

    assert result["status"] == "failed"
    assert "dependency_tree_unlink_failed:web/node_modules:PermissionError" in result["reason"]
    assert dependency_trees.is_link(tree / "web" / "node_modules")
    assert dependency_trees.unlink(tree) == 1  # the kept record still leads the deletion to it
    _assert_canonical_intact(repo)


def test_an_unwritable_record_makes_no_link(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = _canonical(tmp_path)
    tree = _tree(tmp_path)
    _direct_plan(monkeypatch, repo)

    def refuse(_path: Path, _payload: object) -> None:
        raise PermissionError("held")

    monkeypatch.setattr(dependency_trees, "_write_record", refuse)

    assert dependency_trees.link(repo, tree, ["npm --prefix web test"]) == {
        "status": "failed", "reason": "dependency_tree_record_failed:PermissionError",
    }
    assert not os.path.lexists(tree / "web" / "node_modules")


@requires_git
def test_a_read_only_command_links(tmp_path: Path) -> None:
    repo = _canonical(tmp_path, git=True)
    tree = _tree(tmp_path)

    _linked(repo, tree)

    assert dependency_trees.grant_targets(repo, tree) == [str((repo / "web" / "node_modules").resolve())]


# --------------------------------------------------------- workspace packages


@requires_git
def test_a_workspace_package_resolves_to_the_trees_own_copy(tmp_path: Path) -> None:
    repo = tmp_path / "canon"
    repo.mkdir()
    _write(repo / ".gitignore", "node_modules/\n")
    _write(repo / "package.json", json.dumps({"name": "root", "workspaces": ["packages/*"]}))
    _write(repo / "packages" / "pkg" / "package.json", json.dumps({"name": "@scope/pkg"}))
    _write(repo / "packages" / "pkg" / "index.js", "module.exports = 'canonical';\n")
    _commit(repo, ".gitignore", "package.json", "packages/pkg/package.json", "packages/pkg/index.js")
    modules = repo / "node_modules"
    _write(modules / "left-pad" / "index.js", "module.exports = 1;\n")
    _write(modules / ".package-lock.json", "{}")
    (modules / "@scope").mkdir()
    dependency_trees._make_link(str(repo / "packages" / "pkg"), modules / "@scope" / "pkg")

    tree = tmp_path / "rt" / "req" / "worktree"
    _write(tree / "package.json", "{}")
    _write(tree / "packages" / "pkg" / "package.json", "{}")
    _write(tree / "packages" / "pkg" / "index.js", "module.exports = 'candidate';\n")
    (tree.parent / "home").mkdir()

    result = dependency_trees.link(repo, tree, ["npm test"])

    assert result["status"] == "linked", result
    real = os.path.normcase
    assert (tree / "node_modules").is_dir() and not dependency_trees.is_link(tree / "node_modules")
    assert not dependency_trees.is_link(tree / "node_modules" / "@scope")
    assert real(os.path.realpath(tree / "node_modules" / "@scope" / "pkg")) == real(
        os.path.realpath(tree / "packages" / "pkg")
    )
    assert (tree / "node_modules" / "@scope" / "pkg" / "index.js").read_text(encoding="utf-8") == (
        "module.exports = 'candidate';\n"
    )
    assert real(os.path.realpath(tree / "node_modules" / "left-pad")) == real(
        os.path.realpath(modules / "left-pad")
    )
    assert not os.path.lexists(tree / "node_modules" / ".package-lock.json")  # plain files skipped

    worker_workspace._rmtree_workspace_owned(tree.parent)

    assert not os.path.lexists(tree)
    assert (modules / "left-pad" / "index.js").is_file()
    assert (repo / "packages" / "pkg" / "index.js").read_text(encoding="utf-8") == "module.exports = 'canonical';\n"
    assert dependency_trees.is_link(modules / "@scope" / "pkg")


# ------------------------------------------------------- changed-path parity


@requires_git
def test_changed_paths_are_identical_with_and_without_links(tmp_path: Path) -> None:
    repo = _canonical(tmp_path, git=True)
    tree = _git_tree(tmp_path, repo)
    baseline = worker_workspace._worktree_manifest(tree)
    _write(tree / "web" / "package.json", json.dumps({"name": "web", "version": "2"}))
    _write(tree / "web" / "new.js", "1;\n")
    workspace = worker_workspace.WorkerWorkspace(
        request_id="req", repo=repo, path=tree, home=tree.parent / "home", allowed_writes=(),
        parent_baseline={}, workspace_baseline={}, tree_baseline=baseline,
    )
    observed = worker_workspace.changed_paths(workspace)
    manifest = worker_workspace._manifest_changed_paths(workspace, git_phase="nf03088")

    _linked(repo, tree)

    assert worker_workspace.changed_paths(workspace) == observed == ["web/new.js", "web/package.json"]
    assert worker_workspace._manifest_changed_paths(workspace, git_phase="nf03088") == manifest == observed


def test_the_manifest_walk_drops_a_junction_it_descends(tmp_path: Path) -> None:
    """The git-free fallback observation: same rows with the link as without."""
    repo = _canonical(tmp_path)
    tree = _tree(tmp_path)
    baseline = worker_workspace._worktree_manifest(tree)
    _write(tree / "web" / "new.js", "1;\n")
    workspace = worker_workspace.WorkerWorkspace(
        request_id="req", repo=repo, path=tree, home=tree.parent / "home", allowed_writes=(),
        parent_baseline={}, workspace_baseline={}, tree_baseline=baseline,
    )
    without = worker_workspace._manifest_changed_paths(workspace, git_phase="nf03088")

    _recorded_link(repo, tree)

    assert worker_workspace._manifest_changed_paths(workspace, git_phase="nf03088") == without == ["web/new.js"]


def test_a_symlink_status_row_is_dropped_only_while_it_is_the_recorded_link(tmp_path: Path) -> None:
    """The POSIX symlink row (``node_modules/`` does not match a link) through the same helper."""
    repo = _canonical(tmp_path)
    tree = _tree(tmp_path)
    link = _recorded_link(repo, tree)
    rows = {"web/node_modules", "web/node_modules/left-pad/index.js", "web/new.js"}

    assert dependency_trees.drop_links(tree, rows) == {"web/new.js"}

    dependency_trees._remove_link(link)
    link.mkdir()  # no longer the recorded link: a real candidate directory
    assert dependency_trees.drop_links(tree, rows) == rows


# ----------------------------------------------------------------- sandboxes


def test_linux_binds_publish_the_canonical_directory_read_only(tmp_path: Path) -> None:
    repo = _canonical(tmp_path)
    tree = _tree(tmp_path)
    _recorded_link(repo, tree)
    canonical = str(repo.resolve() / "web" / "node_modules")

    binds = dependency_tree_binds(repo, tree)

    assert binds[-3:] == ["--ro-bind", canonical, canonical]
    assert str(tree / "web" / "node_modules") not in binds


@requires_git
def test_a_repository_without_manifests_costs_one_git_ls_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "plain"
    repo.mkdir()
    _write(repo / "README.md", "x\n")
    _commit(repo, "README.md")
    tree = tmp_path / "rt" / "req" / "worktree"
    tree.mkdir(parents=True)
    (tree.parent / "home").mkdir()
    calls: list[list[str]] = []
    real_git = dependency_trees._git

    def counting(repo_path: Path, args: list[str], stdin: bytes | None = None):
        calls.append(list(args))
        return real_git(repo_path, args, stdin)

    monkeypatch.setattr(dependency_trees, "_git", counting)

    assert dependency_trees.link(repo, tree, ["python -m pytest -q"]) == {"status": "none"}
    assert [args[0] for args in calls] == ["ls-files"]
    assert not dependency_trees.record_path(tree).exists()


def test_a_tree_without_a_record_gets_no_grant_bind_or_drop(tmp_path: Path) -> None:
    tree = tmp_path / "rt" / "req" / "worktree"
    tree.mkdir(parents=True)
    (tree.parent / "home").mkdir()

    assert dependency_trees.appcontainer_grants(tmp_path, tree, lambda *a, **k: a) == []
    assert dependency_tree_binds(tmp_path, tree) == []
    assert dependency_trees.drop_links(tree, {"a.py"}) == {"a.py"}
    assert dependency_trees.unlink(tree) == 0


# --------------------------------------------------------- npm validation support


def _ext(root: Path, lockfile: str = "package-lock.json") -> Path:
    ext = root / "ext"
    _write(ext / "package.json", json.dumps({"name": "ext", "dependencies": {"left-pad": "1.3.0"}}))
    if lockfile == "package-lock.json":
        lock = {"lockfileVersion": 3, "packages": {"": {"name": "ext"}, "node_modules/left-pad": {}}}
        _write(ext / lockfile, json.dumps(lock))
    else:
        _write(ext / lockfile, "# lock\n")
    return ext


_EXT_GATE = ["npm --prefix ext test"]


@pytest.mark.parametrize(
    ("lockfile", "installer"),
    [("package-lock.json", "npm ci"), ("yarn.lock", "yarn install"), ("pnpm-lock.yaml", "pnpm install")],
)
def test_npm_support_needs_the_installed_tree_and_names_the_remedy(
    tmp_path: Path, lockfile: str, installer: str
) -> None:
    ext = _ext(tmp_path, lockfile)

    with pytest.raises(worker_workspace.WorkspaceError) as refused:
        worker_workspace._npm_validation_support(tmp_path, _EXT_GATE)
    assert str(refused.value) == (
        "validation_npm_dependency_tree_unbound:ext:1:"
        f"install the dependencies in the repository ({installer} in ext)"
    )

    _write(ext / "node_modules" / "left-pad" / "index.js", "1;\n")
    rows = worker_workspace._npm_validation_support(tmp_path, _EXT_GATE)

    assert {"ext/package.json", f"ext/{lockfile}"} <= set(rows)
    assert not any("node_modules" in row for row in rows)


@requires_git
def test_the_combined_tree_identity_follows_the_install_marker(tmp_path: Path) -> None:
    """A validation result measured against one install is never reused after a reinstall."""
    from types import SimpleNamespace

    from aiworkhub import process_launcher_validation as plv

    repo = _canonical(tmp_path, git=True)
    workspace = SimpleNamespace(repo=repo, path=repo, base_oid="HEAD", request_id="r")

    def identity() -> object:
        found = plv.combined_tree_identity(
            workspace, {"validation": ["npm --prefix web test"]}, {}, (), route_resolver=lambda _meta: {}
        )
        assert found is not None
        return found.run_inputs, str(found)

    first = identity()
    assert identity() == first
    (repo / "web" / "node_modules" / ".package-lock.json").write_text('{"v": 2}', encoding="utf-8")
    reinstalled = identity()

    assert reinstalled[0] != first[0]
    assert reinstalled[1] != first[1]
    assert dependency_trees.install_identity(repo)[0].startswith("web/node_modules:.package-lock.json:")


def test_npm_support_without_dependencies_needs_no_install(tmp_path: Path) -> None:
    _write(tmp_path / "ext" / "package.json", json.dumps({"name": "ext"}))
    _write(tmp_path / "ext" / "yarn.lock", "# lock\n")

    rows = worker_workspace._npm_validation_support(tmp_path, _EXT_GATE)

    assert "ext/package.json" in rows
