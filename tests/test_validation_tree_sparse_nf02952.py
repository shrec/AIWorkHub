"""NF-2026-02952: validation-class trees honour a per-repo ``validation_checkout``.

``validation_checkout`` (``.aiworkhub/config/project.json``) absent or ``"full"``
keeps every combined, neighbour-base, host-base and reproduction tree the whole
``HEAD`` tree (``git sparse-checkout disable``).  ``"sparse"`` keeps the worker
seed closure plus materialize globs; tests chosen later join with their import
closure; a run failing on a missing tracked input expands that tree to full once
and reruns.  Pinned-base trees are created ``--no-checkout`` and never write the
full tree before their sparse set.  ``forbidden`` never shapes any tree.
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

_SRC = Path(__file__).resolve().parents[1] / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from aiworkhub import (  # noqa: E402
    accept_neighbour_tests,
    validation_runner,
    worker_materialize,
    worker_workspace,
)
from aiworkhub.worker_materialize import CardCheckoutError  # noqa: E402

BIG = "data/big.bin"
BIG_BYTES = 256 * 1024
FILES = {
    "pyproject.toml": "[project]\nname = 'fixture'\nversion = '0'\n",
    "src/app.py": "from pkg import helper\nVALUE = helper.ONE\n",
    "pkg/__init__.py": "",
    "pkg/helper.py": "ONE = 1\n",
    "pkg/extra.py": "TWO = 2\n",
    "tests/test_app.py": "from pkg import helper\n\n\ndef test_one():\n    assert helper.ONE == 1\n",
    "configs/a.json": '{"a": 1}\n',
    "README.md": "readme\n",
}
SPARSE = {"validation_checkout": "sparse"}


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=repo, check=True, capture_output=True, text=True
    ).stdout


def _write_config(root: Path, config: dict[str, Any]) -> None:
    target = root / ".aiworkhub" / "config" / "project.json"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(config), encoding="utf-8")


def _repo(tmp_path: Path, config: dict[str, Any] | None = None) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    probe = subprocess.run(
        ["git", "init", "-q"], cwd=str(repo), env=worker_workspace._git_environment(),
        stdin=subprocess.DEVNULL, capture_output=True, text=True, check=False,
    )
    if "unable to get current working directory" in probe.stderr:
        pytest.skip("validation_unsupported_in_sandbox: git cannot read its working directory")
    assert probe.returncode == 0, probe.stderr[-2000:]
    _git(repo, "config", "user.email", "a@b.c")
    _git(repo, "config", "user.name", "tester")
    files = {**FILES, ".gitignore": ".aiworkhub/runtime/\n"}
    for relative, text in files.items():
        target = repo / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")
    (repo / BIG).parent.mkdir(parents=True, exist_ok=True)
    (repo / BIG).write_bytes(b"\0" * BIG_BYTES)
    if config is not None:
        _write_config(repo, config)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "initial")
    return repo


def _card(**extra: Any) -> dict[str, Any]:
    return {
        "allowed_writes": ["src/app.py"],
        "required_outputs": [],
        "read_first": [],
        "immutable_inputs": [],
        **extra,
    }


def _sparse_enabled(path: Path) -> bool:
    result = subprocess.run(
        ["git", "config", "--bool", "core.sparseCheckout"],
        cwd=path, capture_output=True, text=True, check=False,
    )
    return result.stdout.strip() == "true"


def _git_kwargs() -> dict[str, Any]:
    return {"run": worker_workspace._run, "timeout": 120, "failure": RuntimeError}


@pytest.fixture
def workspaces():
    created: list = []
    yield created
    for workspace in created:
        worker_workspace.cleanup_workspace(workspace.repo, workspace.path, workspace.home)


def _create(repo: Path, request_id: str, card: dict[str, Any], created: list) -> Any:
    workspace = worker_workspace.create_workspace(repo, request_id, card, "validation")
    created.append(workspace)
    return workspace


class _Recorder:
    def __init__(self) -> None:
        self.calls: list[tuple[list[str], str | None]] = []

    def __call__(self, argv, **kwargs):
        self.calls.append((list(argv), kwargs.get("input_text")))
        return subprocess.CompletedProcess(argv, 0, "", "")


# --- the config value ---------------------------------------------------------------


@pytest.mark.parametrize(
    ("config", "expected"),
    [
        (None, "full"),
        ({}, "full"),
        ({"validation_checkout": "full"}, "full"),
        ({"validation_checkout": " Sparse "}, "sparse"),
    ],
)
def test_validation_checkout_absent_is_full(tmp_path: Path, config, expected) -> None:
    if config is not None:
        _write_config(tmp_path, config)
    assert worker_materialize.repo_validation_checkout(tmp_path) == expected


@pytest.mark.parametrize("value", ["partial", "", None, 3, ["sparse"]])
def test_malformed_validation_checkout_fails_closed(tmp_path: Path, value) -> None:
    _write_config(tmp_path, {"validation_checkout": value})
    with pytest.raises(CardCheckoutError, match="^validation_checkout_invalid:unknown_value:"):
        worker_materialize.repo_validation_checkout(tmp_path)

    def no_git(*_args, **_kwargs):
        raise AssertionError("a refused config runs no Git step")

    with pytest.raises(RuntimeError, match="^validation_checkout_invalid:unknown_value:"):
        worker_materialize.expand_full_tree(
            tmp_path, _card(), tmp_path, run=no_git, timeout=5, failure=RuntimeError
        )


# --- the expansion step (fake Git) ------------------------------------------------


@pytest.mark.parametrize("config", [None, {"validation_checkout": "full"}])
def test_full_mode_is_exactly_sparse_checkout_disable(tmp_path: Path, config) -> None:
    if config is not None:
        _write_config(tmp_path, config)
    (tmp_path / "kept.txt").write_bytes(b"12345")
    run = _Recorder()
    record = worker_materialize.expand_full_tree(
        tmp_path, _card(forbidden=["kept.txt"]), tmp_path, run=run, timeout=5,
        failure=RuntimeError,
    )
    assert run.calls == [(["git", "sparse-checkout", "disable"], None)]
    assert record["validation_checkout"] == "full"
    assert record["files"] >= 1 and record["bytes"] >= 5


def test_card_checkout_full_wins_over_sparse_validation_checkout(tmp_path: Path) -> None:
    _write_config(tmp_path, SPARSE)
    run = _Recorder()
    record = worker_materialize.expand_full_tree(
        tmp_path, _card(checkout="full"), tmp_path, run=run, timeout=5, failure=RuntimeError
    )
    assert run.calls == [(["git", "sparse-checkout", "disable"], None)]
    assert record["validation_checkout"] == "full"


def test_sparse_mode_adds_only_materialize_globs_and_never_forbidden(tmp_path: Path) -> None:
    _write_config(tmp_path, {**SPARSE, "worker_materialize": ["configs/**"]})
    run = _Recorder()
    card = _card(materialize=["docs"], forbidden=["configs/a.json", "src/app.py"])
    record = worker_materialize.expand_full_tree(
        tmp_path, card, tmp_path, run=run, timeout=5, failure=RuntimeError
    )
    assert run.calls == [(["git", "sparse-checkout", "add", "--stdin"], "/configs/**\n/docs\n")]
    assert record["validation_checkout"] == "sparse"
    assert record["materialize"] == ["configs/**", "docs"]


def test_sparse_mode_without_globs_runs_no_git(tmp_path: Path) -> None:
    _write_config(tmp_path, SPARSE)
    run = _Recorder()
    record = worker_materialize.expand_full_tree(
        tmp_path, _card(), tmp_path, run=run, timeout=5, failure=RuntimeError
    )
    assert run.calls == []
    assert record["validation_checkout"] == "sparse"


# --- real validation trees ----------------------------------------------------------


def test_full_combined_tree_is_the_whole_head_tree(tmp_path: Path, workspaces) -> None:
    repo = _repo(tmp_path)
    source = _create(repo, "req-nf02952-full-src", _card(), workspaces)
    (source.path / "src/app.py").write_text("VALUE = 2\n", encoding="utf-8")
    combined, info = worker_workspace.create_combined_validation_workspace(
        source, _card(), ["src/app.py"]
    )
    workspaces.append(combined)
    assert not _sparse_enabled(combined.path)
    assert (combined.path / BIG).stat().st_size == BIG_BYTES
    assert info["validation_tree"]["validation_checkout"] == "full"
    assert info["validation_tree"]["bytes"] >= BIG_BYTES


def test_sparse_combined_tree_keeps_the_closure_and_drops_the_big_file(
    tmp_path: Path, workspaces
) -> None:
    repo = _repo(tmp_path, {**SPARSE, "worker_materialize": ["configs/**"]})
    card = _card(forbidden=["configs/a.json"])
    source = _create(repo, "req-nf02952-sparse-src", card, workspaces)
    (source.path / "src/app.py").write_text("VALUE = 3\n", encoding="utf-8")
    combined, info = worker_workspace.create_combined_validation_workspace(
        source, card, ["src/app.py"]
    )
    workspaces.append(combined)
    assert _sparse_enabled(combined.path)
    assert (combined.path / "src/app.py").read_text(encoding="utf-8") == "VALUE = 3\n"
    assert (combined.path / "configs/a.json").is_file()  # materialize; forbidden is write-only
    assert not (combined.path / BIG).exists()
    assert not (combined.path / "README.md").exists()
    record = info["validation_tree"]
    assert record["validation_checkout"] == "sparse"
    assert isinstance(record["files"], int) and 0 < record["bytes"] < BIG_BYTES


def test_pinned_base_is_no_checkout_and_never_holds_the_full_tree(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _repo(tmp_path, SPARSE).resolve()
    real_run = worker_workspace._run
    argvs: list[list[str]] = []
    big_seen: list[list[str]] = []

    def spy(argv, **kwargs):
        result = real_run(argv, **kwargs)
        argvs.append(list(argv))
        cwd = Path(kwargs.get("cwd") or repo).resolve()
        if cwd != repo and (cwd / BIG).exists():
            big_seen.append(list(argv))
        return result

    monkeypatch.setattr(worker_workspace, "_run", spy)
    holder = SimpleNamespace(repo=repo, allowed_writes=("src/app.py",))
    with accept_neighbour_tests.base_commit_workspace(holder, _card()) as base:
        assert _sparse_enabled(base.path)
        assert (base.path / "src/app.py").is_file()
        assert not (base.path / BIG).exists()
    adds = [argv for argv in argvs if argv[1:3] == ["worktree", "add"]]
    assert adds and all("--no-checkout" in argv for argv in adds)
    assert big_seen == []


def test_pinned_closure_equals_the_full_checkout_closure(tmp_path: Path) -> None:
    repo = _repo(tmp_path, SPARSE)
    for relative, text in {
        "conftest.py": "import pkg\n",
        "tests/conftest.py": "",
    }.items():
        (repo / relative).write_text(text, encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "conftest")
    oid = _git(repo, "rev-parse", "HEAD").strip()
    # Live drift after the pin: an import the pinned commit never had.
    (repo / "pkg/helper.py").write_text("from pkg import extra\nONE = 1\n", encoding="utf-8")
    card = _card(validation=["python -m pytest -q tests/test_app.py"])
    allowed = ("src/app.py",)
    full = tmp_path / "full"
    sparse = tmp_path / "sparse"
    _git(repo, "worktree", "add", "--detach", str(full), oid)
    _git(repo, "worktree", "add", "--detach", "--no-checkout", str(sparse), oid)
    try:
        expected = worker_workspace._declared_workspace_seed_closure(full, card, allowed)
        got = worker_materialize.pinned_seed_closure(
            sparse, repo, card, allowed,
            resolve=worker_workspace._declared_workspace_seed_closure,
            pattern=worker_workspace._sparse_checkout_pattern, **_git_kwargs(),
        )
        assert list(got[0]) == list(expected[0])
        assert tuple(got[1]) == tuple(expected[1])
        assert list(got[2]) == list(expected[2])
        assert "tests/test_app.py" in got[2]
        assert not (sparse / BIG).exists()
    finally:
        for path in (full, sparse):
            _git(repo, "worktree", "remove", "--force", str(path))


def test_pinned_only_dependency_joins_the_pinned_closure(tmp_path: Path) -> None:
    """NF-2026-02988: a module only the pinned commit has is resolved, not dropped."""
    repo = _repo(tmp_path, SPARSE)
    (repo / "src/app.py").write_text("from base_dep import VALUE\n", encoding="utf-8")
    # A pinned-only chain (one bootstrap round per hop) and an unrelated module.
    (repo / "src/base_dep.py").write_text(
        "from base_helper import HELP\nVALUE = 'base'\n", encoding="utf-8"
    )
    (repo / "src/base_helper.py").write_text("HELP = 1\n", encoding="utf-8")
    (repo / "src/unrelated.py").write_text("UNRELATED = 1\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "pinned dependency")
    oid = _git(repo, "rev-parse", "HEAD").strip()
    # The live successor imports something else and no longer has the pinned one.
    (repo / "src/app.py").write_text("from live_dep import VALUE\n", encoding="utf-8")
    (repo / "src/live_dep.py").write_text("VALUE = 'live'\n", encoding="utf-8")
    _git(repo, "rm", "-q", "src/base_dep.py", "src/base_helper.py")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "live successor")
    card = _card(validation=["python -m mypy src/app.py"])
    allowed = ("src/app.py",)
    full = tmp_path / "full"
    sparse = tmp_path / "sparse"
    _git(repo, "worktree", "add", "--detach", str(full), oid)
    _git(repo, "worktree", "add", "--detach", "--no-checkout", str(sparse), oid)
    try:
        expected = worker_workspace._declared_workspace_seed_closure(full, card, allowed)
        fallback: list[str] = []
        got = worker_materialize.pinned_seed_closure(
            sparse, repo, card, allowed,
            resolve=worker_workspace._declared_workspace_seed_closure,
            pattern=worker_workspace._sparse_checkout_pattern, full_fallback=fallback,
            **_git_kwargs(),
        )
        assert "src/base_dep.py" in got[2]
        assert "src/base_helper.py" in got[2]
        assert "src/live_dep.py" not in got[2]
        assert list(got[2]) == list(expected[2])
        assert fallback == []
        assert not (sparse / BIG).exists()
        # The bootstrap shows what the closure names, never every pinned source.
        assert not (sparse / "src/unrelated.py").exists()
    finally:
        for path in (full, sparse):
            _git(repo, "worktree", "remove", "--force", str(path))


@pytest.mark.parametrize("mode", ["refuses", "never_converges"])
def test_unknown_pinned_closure_falls_back_to_the_full_pinned_tree(
    tmp_path: Path, mode: str
) -> None:
    """NF-2026-02988: an unknown closure fails closed to the full pinned commit."""
    repo = _repo(tmp_path, SPARSE)
    oid = _git(repo, "rev-parse", "HEAD").strip()
    (repo / "src/app.py").write_text("VALUE = 'live'\n", encoding="utf-8")
    _git(repo, "commit", "-q", "-am", "live successor")

    def resolver_for(tree: Path):
        rounds = [0]

        def resolve(root, card, allowed):
            if Path(root).resolve() == tree.resolve() and not (tree / BIG).exists():
                if mode == "refuses":
                    raise RuntimeError("closure unknown on the bootstrap view")
                rounds[0] += 1
                return [], (), [f"gen/round_{rounds[0]}.py"]
            return ["src/app.py"], (), ["src/app.py"]

        return resolve

    fallen = tmp_path / "fallen"
    strict = tmp_path / "strict"
    for tree in (fallen, strict):
        _git(repo, "worktree", "add", "--detach", "--no-checkout", str(tree), oid)
    try:
        fallback: list[str] = []
        got = worker_materialize.pinned_seed_closure(
            fallen, repo, _card(), ("src/app.py",), resolve=resolver_for(fallen),
            pattern=worker_workspace._sparse_checkout_pattern, full_fallback=fallback,
            **_git_kwargs(),
        )
        assert list(got[2]) == ["src/app.py"]
        assert len(fallback) == 1
        assert fallback[0].startswith(
            worker_materialize.EXPANDED_FULL_PREFIX
            + worker_materialize.PINNED_FULL_FALLBACK_REASON
        )
        assert not _sparse_enabled(fallen)
        assert (fallen / BIG).stat().st_size == BIG_BYTES
        assert _git(fallen, "rev-parse", "HEAD").strip() == oid
        assert (fallen / "src/app.py").read_text(encoding="utf-8") == FILES["src/app.py"]
        # Without a fallback list the unknown closure still refuses.
        with pytest.raises(RuntimeError):
            worker_materialize.pinned_seed_closure(
                strict, repo, _card(), ("src/app.py",), resolve=resolver_for(strict),
                pattern=worker_workspace._sparse_checkout_pattern, **_git_kwargs(),
            )
    finally:
        for tree in (fallen, strict):
            _git(repo, "worktree", "remove", "--force", str(tree))


# --- tests chosen later, and the missing-input fallback ---------------------------


def _sparse_tree(tmp_path: Path, workspaces: list, request_id: str) -> tuple[Path, Any, dict]:
    repo = _repo(tmp_path, SPARSE)
    tree = _create(repo, request_id, _card(), workspaces)
    record = worker_materialize.expand_full_tree(tree.path, _card(), repo, **_git_kwargs())
    assert record["validation_checkout"] == "sparse"
    assert _sparse_enabled(tree.path)
    return repo, tree, record


def test_selected_tests_join_with_their_import_closure(tmp_path: Path, workspaces) -> None:
    repo, tree, _record = _sparse_tree(tmp_path, workspaces, "req-nf02952-select")
    assert not (tree.path / "tests/test_app.py").exists()
    notes: dict[str, Any] = {}
    added = worker_materialize.add_validation_closure(
        tree.path, repo, ["tests/test_app.py::test_one"], record=notes, **_git_kwargs()
    )
    assert "tests/test_app.py" in added
    assert (tree.path / "tests/test_app.py").is_file()
    assert (tree.path / "pkg/helper.py").is_file()
    assert not (tree.path / BIG).exists()
    assert _sparse_enabled(tree.path)
    assert notes["validation_tree_added_paths"] == len(added)


def test_full_mode_adds_nothing_and_runs_no_git(tmp_path: Path) -> None:
    def no_git(*_args, **_kwargs):
        raise AssertionError("full mode runs no Git step")

    assert worker_materialize.add_validation_closure(
        tmp_path, tmp_path, ["tests/test_app.py"], run=no_git, timeout=5, failure=RuntimeError
    ) == []
    assert worker_materialize.rerun_full_on_missing_input(
        tmp_path, tmp_path, lambda: ["ok"], run=no_git, timeout=5, failure=RuntimeError
    ) == ["ok"]


def _attempt(tree: Any, *, raises: bool = False):
    calls: list[bool] = []
    red = {"returncode": 1, "stdout_tail": "E   ModuleNotFoundError: No module named 'pkg.extra'\n"}
    green = {"returncode": 0, "stdout_tail": "1 passed\n"}

    class Red(Exception):
        results = [red]

    def attempt() -> list[dict[str, Any]]:
        present = (tree.path / "pkg/extra.py").is_file()
        calls.append(present)
        if present:
            return [green]
        if raises:
            raise Red("validation_failed")
        return [red]

    return calls, attempt, green


@pytest.mark.parametrize("raises", [False, True])
def test_missing_input_expands_to_full_once_and_reruns(
    tmp_path: Path, workspaces, raises: bool
) -> None:
    repo, tree, _record = _sparse_tree(tmp_path, workspaces, f"req-nf02952-fb-{int(raises)}")
    assert not (tree.path / "pkg/extra.py").exists()
    calls, attempt, green = _attempt(tree, raises=raises)
    notes: dict[str, Any] = {}
    rows = worker_materialize.rerun_full_on_missing_input(
        tree.path, repo, attempt, record=notes, **_git_kwargs()
    )
    assert calls == [False, True]
    assert rows == [green]
    assert notes == {
        "validation_tree_expanded_full": "validation_tree_expanded_full:module_not_found:pkg.extra"
    }
    assert not _sparse_enabled(tree.path)
    assert (tree.path / BIG).stat().st_size == BIG_BYTES
    # The outcome equals the full-tree run's, and a full tree never expands again.
    again: dict[str, Any] = {}
    assert worker_materialize.rerun_full_on_missing_input(
        tree.path, repo, attempt, record=again, **_git_kwargs()
    ) == rows
    assert calls == [False, True, True] and again == {}


def test_a_candidate_failure_is_never_retried(tmp_path: Path, workspaces) -> None:
    repo, tree, _record = _sparse_tree(tmp_path, workspaces, "req-nf02952-red")
    calls: list[int] = []
    red = [{"returncode": 1, "stdout_tail": "ModuleNotFoundError: No module named 'numpy'\n"}]

    def attempt() -> list[dict[str, Any]]:
        calls.append(1)
        return red

    notes: dict[str, Any] = {}
    assert worker_materialize.rerun_full_on_missing_input(
        tree.path, repo, attempt, record=notes, **_git_kwargs()
    ) == red
    assert calls == [1] and notes == {}
    assert _sparse_enabled(tree.path)


def test_missing_input_signature_names_only_missing_tracked_inputs() -> None:
    gone = {"tests/test_x.py", "pkg/gone.py", "data/in.csv"}

    def sig(row: dict[str, Any]) -> str | None:
        return validation_runner.missing_input_signature(row, missing_tracked=gone.__contains__)

    not_found = "ERROR: file or directory not found: tests/test_x.py::test_a\n"
    assert sig({"returncode": 4, "stdout_tail": not_found}) == (
        "pytest_file_not_found:tests/test_x.py"
    )
    assert sig({"returncode": 1, "stdout_tail": not_found}) is None
    assert sig({"returncode": 2, "stderr_tail": "No module named 'pkg.gone'"}) == (
        "module_not_found:pkg.gone"
    )
    assert sig({"returncode": 2, "stdout_tail": "No module named 'numpy'"}) is None
    assert sig({
        "returncode": 1, "stdout_tail": "ImportError: cannot import name 'gone' from 'pkg' (x)",
    }) == "import_error:pkg.gone"
    assert sig({
        "returncode": 1,
        "stdout_tail": "FileNotFoundError: [Errno 2] No such file or directory: 'data/in.csv'",
    }) == "enoent:data/in.csv"
    assert sig({"returncode": 0, "stdout_tail": "No module named 'pkg.gone'"}) is None
    assert sig({
        "returncode": 1, "timed_out": True, "stdout_tail": "No module named 'pkg.gone'",
    }) is None


def test_closure_add_skips_unsafe_names_and_a_tree_a_sibling_expanded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tree, repo = tmp_path / "tree", tmp_path / "repo"
    tree.mkdir()
    (repo / "tests").mkdir(parents=True)
    (repo / "tests/test_x.py").write_text("def test_x():\n    pass\n", encoding="utf-8")

    def no_git(*_args, **_kwargs):
        raise AssertionError("no sparse step may run here")

    kwargs = {"run": no_git, "timeout": 5, "failure": RuntimeError}
    monkeypatch.setattr(worker_materialize, "sparse_validation_tree", lambda *a, **k: True)
    # Names outside the tree are dropped before any closure or Git step.
    assert worker_materialize.add_validation_closure(
        tree, repo, ["../outside.py", "..\\up.py", "/elsewhere/t.py"], **kwargs
    ) == []
    # Sparse at entry, full once the lock is held: no add on the expanded tree.
    answers = iter([True, False])
    monkeypatch.setattr(
        worker_materialize, "sparse_validation_tree", lambda *a, **k: next(answers)
    )
    assert worker_materialize.add_validation_closure(
        tree, repo, ["tests/test_x.py"], **kwargs
    ) == []
