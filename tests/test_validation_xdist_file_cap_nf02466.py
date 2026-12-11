"""NF-2026-02466: under ``--dist loadfile`` xdist workers are capped at the file count."""

from __future__ import annotations

from pathlib import Path

import pytest

from aiworkhub import parallelism, platform_io
from aiworkhub import validation_runner as vr
from aiworkhub import worker_workspace as ww

GIB = 1 << 30
PY = ["python", "-m", "pytest", "-q"]
LOADFILE = '[tool.pytest.ini_options]\naddopts = "-n auto --dist loadfile"\n'


@pytest.fixture(autouse=True)
def _host_bound_12(monkeypatch):
    # 16 cores, 25% headroom, ample memory -> host bound 12.
    monkeypatch.setattr(parallelism, "get_cpu_capacity", lambda: 16)
    monkeypatch.setattr(platform_io, "available_memory_bytes", lambda *a, **k: 64 * GIB)
    assert vr.bounded_xdist_workers() == 12


def _tree(root: Path, name: str = "pyproject.toml", text: str = LOADFILE) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    (root / name).write_text(text, encoding="utf-8")
    return root


def _cap(argv, tree: Path, env=None, cwd: Path | None = None):
    return vr.cap_pytest_xdist_argv(argv, cwd=tree if cwd is None else cwd, root=tree, env=env)


def test_one_file_runs_without_workers(tmp_path):
    tree = _tree(tmp_path)
    assert _cap(PY + ["tests/a.py"], tree) == PY + ["tests/a.py", "-n", "0"]
    # node ids of one file are one file
    nodes = ["tests/a.py::test_x", "tests/a.py::T::test_y[1-2]", "./tests/a.py"]
    assert _cap(PY + nodes, tree) == PY + nodes + ["-n", "0"]


def test_three_files_run_three_workers(tmp_path):
    tree = _tree(tmp_path)
    files = ["tests/a.py", "tests/b.py", "tests/c.py::test_z"]
    assert _cap(PY + files, tree) == PY + files + ["-n", "3"]


def test_thirty_files_run_host_bound(tmp_path):
    tree = _tree(tmp_path)
    files = [f"tests/test_{i}.py" for i in range(30)]
    assert _cap(PY + files, tree) == PY + files + ["-n", "12"]


@pytest.mark.parametrize(
    "targets",
    [
        ["tests"],
        ["tests/a.py", "tests"],
        ["tests/test_*.py"],
        ["-k", "slow"],
        ["-m", "unit"],
        ["--pyargs", "aiworkhub"],
        [],
    ],
)
def test_directory_glob_or_unknown_target_is_unchanged(tmp_path, targets):
    tree = _tree(tmp_path)
    argv = PY + targets
    assert _cap(argv, tree) == argv


def test_non_loadfile_distribution_is_unchanged(tmp_path):
    tree = _tree(tmp_path)
    for tail in (["--dist", "load"], ["--dist=loadscope"], ["--dist", "worksteal"]):
        argv = PY + ["tests/a.py", *tail]
        assert _cap(argv, tree) == argv
    load_tree = _tree(
        tmp_path / "load", text='[tool.pytest.ini_options]\naddopts = "-n auto --dist load"\n'
    )
    argv = PY + ["tests/a.py"]
    assert _cap(argv, load_tree) == argv
    # argv's --dist wins over the config's, as on pytest's own command line
    assert _cap(argv + ["--dist", "loadfile"], load_tree) == argv + [
        "--dist", "loadfile", "-n", "0",
    ]


def test_pytest_addopts_env_layer_sits_between_config_and_argv(tmp_path):
    tree = _tree(tmp_path)
    argv = PY + ["tests/a.py", "tests/b.py"]
    assert _cap(argv, tree, env={"PYTEST_ADDOPTS": "--dist load"}) == argv
    assert _cap(argv, tree, env={"PYTEST_ADDOPTS": "-n 0"}) == argv
    assert _cap(argv, tree, env={"PYTEST_ADDOPTS": "-p no:cacheprovider -rs"}) == argv + [
        "-n", "2",
    ]
    no_config = tmp_path / "bare"
    no_config.mkdir()
    _tree(no_config, "pytest.ini", "[pytest]\n")
    env = {"PYTEST_ADDOPTS": "-n 8 --dist=loadfile"}
    assert _cap(argv, no_config, env=env) == argv + ["-n", "2"]


def test_explicit_n_zero_and_absent_n_are_unchanged(tmp_path):
    tree = _tree(tmp_path)
    for argv in (
        PY + ["-n", "0", "tests/a.py"],
        PY + ["tests/a.py", "-n0"],
        PY + ["tests/a.py", "--numprocesses=0"],
        PY + ["tests/a.py", "-p", "no:xdist"],
    ):
        assert _cap(argv, tree) == argv
    only_dist = _tree(
        tmp_path / "d", text='[tool.pytest.ini_options]\naddopts = "--dist loadfile"\n'
    )
    argv = PY + ["tests/a.py"]
    assert _cap(argv, only_dist) == argv  # no -n anywhere: never turned on


def test_explicit_argv_n_is_rewritten_in_place(tmp_path):
    tree = _tree(tmp_path)
    files = ["tests/a.py", "tests/b.py"]
    assert _cap(PY + ["-n", "auto", *files], tree) == PY + ["-n", "2", *files]
    assert _cap(PY + ["-n8", *files], tree) == PY + ["-n2", *files]
    assert _cap(PY + ["--numprocesses=8", files[0]], tree) == PY + [
        "--numprocesses=0", files[0],
    ]
    # never raised: an explicit -n 2 over three files stays 2
    three = [*files, "tests/c.py"]
    assert _cap(PY + ["-n", "2", *three], tree) == PY + ["-n", "2", *three]


@pytest.mark.parametrize(
    ("name", "text"),
    [
        ("pyproject.toml", LOADFILE),
        ("pyproject.toml", '[tool.pytest.ini_options]\naddopts = ["-n", "auto", "--dist", "loadfile"]\n'),
        ("pytest.ini", "[pytest]\naddopts = -n auto\n    --dist loadfile\n"),
        ("tox.ini", "[pytest]\naddopts = -n auto --dist=loadfile\n"),
        ("setup.cfg", "[tool:pytest]\naddopts = -nauto --dist loadfile\n"),
    ],
)
def test_distribution_read_from_rootdir_config(tmp_path, name, text):
    tree = _tree(tmp_path, name, text)
    files = ["tests/a.py", "tests/b.py", "tests/c.py"]
    assert _cap(PY + files, tree) == PY + files + ["-n", "3"]


def test_config_is_found_from_the_row_cwd_upwards(tmp_path):
    tree = _tree(tmp_path)
    sub = tmp_path / "pkg"
    sub.mkdir()
    assert _cap(PY + ["test_a.py"], tree, cwd=sub) == PY + ["test_a.py", "-n", "0"]


@pytest.mark.parametrize(
    ("name", "text"),
    [
        ("pyproject.toml", "[tool.pytest.ini_options\naddopts = 1\n"),
        ("pyproject.toml", "[tool.pytest]\naddopts = ['-n', 'auto']\n"),
        ("pytest.toml", "[pytest]\naddopts = ['-n', 'auto', '--dist', 'loadfile']\n"),
        ("pytest.ini", "addopts = -n auto --dist loadfile\n"),
        ("pytest.ini", "[pytest]\naddopts = -n auto --dist loadfile 'unterminated\n"),
    ],
)
def test_unreadable_or_unmodelled_config_is_unchanged(tmp_path, name, text):
    tree = _tree(tmp_path, name, text)
    argv = PY + ["tests/a.py"]
    assert _cap(argv, tree) == argv


def test_no_config_beneath_root_or_no_cwd_is_unchanged(tmp_path):
    _tree(tmp_path)
    inner = tmp_path / "inner"
    inner.mkdir()
    argv = PY + ["tests/a.py"]
    assert _cap(argv, inner) == argv  # config sits above the bounded root
    assert ww._normalize_pytest_validation_argv(argv) == argv  # legacy call shape


def test_row_context_and_runner_addopts(tmp_path):
    addopts = ww._RUN_VALIDATIONS_PYTEST_ADDOPTS
    context = vr.pytest_xdist_row_context(tmp_path, "pkg/sub", addopts)
    assert context == {
        "cwd": tmp_path / "pkg" / "sub",
        "root": tmp_path,
        "env": {"PYTEST_ADDOPTS": "-p no:cacheprovider -rs"},
    }
    assert vr.pytest_xdist_row_context(tmp_path, None, "x")["cwd"] == tmp_path


def test_worker_workspace_row_wiring(tmp_path):
    tree = _tree(tmp_path)
    argv = PY + ["tests/a.py"]
    capped = ww._normalize_pytest_validation_argv(argv, tree, None, ww._WORKER_PYTEST_ADDOPTS)
    assert capped == argv + ["-n", "0"]
    assert ww._normalize_pytest_validation_argv(["pytest", "tests/a.py"], tree)[-2:] == ["-n", "0"]
