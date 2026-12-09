"""NF-2026-02577: an over-long pytest row spills its test paths to ``@argfile``."""

from __future__ import annotations

import argparse
from pathlib import Path

import pytest

from aiworkhub import runtime_temp
from aiworkhub.windows_appcontainer import _MAX_COMMAND_LINE_LENGTH, build_command_line

PREFIX = [r"C:\Python\python.exe", "-P", "-m", "pytest"]
OPTIONS_HEAD = [
    "-n", "4", "-p", "no:cacheprovider", "-rfE", "--rootdir=.",
    "--config-file=pyproject.toml",
]


def _paths(total_chars: int) -> list[str]:
    paths: list[str] = []
    size = 0
    index = 0
    while size < total_chars:
        path = f"tests/test_neighbour_selection_module_{index:05d}.py"
        paths.append(path)
        size += len(path) + 1
        index += 1
    return paths


def _row(paths: list[str], scratch: Path) -> list[str]:
    return [*PREFIX, *OPTIONS_HEAD, *paths, "-q", f"--basetemp={scratch / 'b'}"]


def test_long_row_spills_positional_paths_to_argfile(tmp_path: Path) -> None:
    paths = _paths(40_000)
    argv = _row(paths, tmp_path)
    with pytest.raises(ValueError, match="command_line_too_long"):
        build_command_line(argv)

    result = runtime_temp.pytest_argfile_argv(argv, tmp_path, pytest_version="9.1.1")

    argfile = tmp_path / "a.args"
    assert result == [
        *PREFIX, *OPTIONS_HEAD, f"@{argfile}", "-q", f"--basetemp={tmp_path / 'b'}",
    ]
    assert argfile.read_text(encoding="utf-8").splitlines() == paths
    line = build_command_line(result)
    assert len(line) <= _MAX_COMMAND_LINE_LENGTH - runtime_temp.PYTEST_ARGFILE_HEADROOM
    # pytest (>= 8.2) expands the file in place through argparse's fromfile.
    parser = argparse.ArgumentParser(fromfile_prefix_chars="@")
    parser.add_argument("args", nargs="*")
    assert parser.parse_args([f"@{argfile}"]).args == paths


def test_option_values_are_never_moved(tmp_path: Path) -> None:
    paths = _paths(40_000)
    argv = [
        *PREFIX, "-n", "4", "-p", "no:cacheprovider", "-k", "not slow", "-m", "unit",
        "--rootdir", ".", "-c", "pytest.ini", *paths, "-W", "error", "-q",
    ]
    result = runtime_temp.pytest_argfile_argv(argv, tmp_path, pytest_version="8.2.0")
    content = (tmp_path / "a.args").read_text(encoding="utf-8").splitlines()
    assert content == paths
    for value in ("4", "no:cacheprovider", "not slow", "unit", ".", "pytest.ini", "error"):
        assert value in result
        assert value not in content
    assert result == [
        *PREFIX, "-n", "4", "-p", "no:cacheprovider", "-k", "not slow", "-m", "unit",
        "--rootdir", ".", "-c", "pytest.ini", f"@{tmp_path / 'a.args'}", "-W", "error", "-q",
    ]


def test_short_row_is_byte_identical_and_writes_nothing(tmp_path: Path) -> None:
    argv = _row(["tests/test_a.py", "tests/test_b.py"], tmp_path)
    result = runtime_temp.pytest_argfile_argv(argv, tmp_path, pytest_version="9.1.1")
    assert result == argv
    assert list(tmp_path.iterdir()) == []


def test_short_row_never_evaluates_the_version(tmp_path: Path) -> None:
    def explode() -> str:
        raise AssertionError("version probed for an under-limit row")

    argv = _row(["tests/test_a.py"], tmp_path)
    assert runtime_temp.pytest_argfile_argv(argv, tmp_path, pytest_version=explode) == argv


def test_no_scratch_keeps_argv_and_downstream_refusal(tmp_path: Path) -> None:
    argv = _row(_paths(40_000), tmp_path)
    result = runtime_temp.pytest_argfile_argv(argv, None, pytest_version="9.1.1")
    assert result == argv
    with pytest.raises(ValueError, match="command_line_too_long"):
        build_command_line(result)


@pytest.mark.parametrize("version", ["8.1.9", "7.4.4", "", "unknown"])
def test_old_or_unknown_pytest_keeps_refusal(tmp_path: Path, version: str) -> None:
    argv = _row(_paths(40_000), tmp_path)
    assert runtime_temp.pytest_argfile_argv(argv, tmp_path, pytest_version=version) == argv
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize(
    ("version", "expected"),
    [
        ("8.2.0", True), ("9.1.1", True), ("pytest 9.1.1", True), ("10.0", True),
        ("8.1.9", False), ("7.4.4", False), ("", False), ("garbage", False),
    ],
)
def test_pytest_supports_argfile(version: str, expected: bool) -> None:
    assert runtime_temp.pytest_supports_argfile(version) is expected


def test_still_over_limit_after_spill_is_unchanged(tmp_path: Path) -> None:
    argv = [*PREFIX, f"--deselect={'x' * 40_000}", *_paths(2_000)]
    result = runtime_temp.pytest_argfile_argv(argv, tmp_path, pytest_version="9.1.1")
    assert result == argv
    assert list(tmp_path.iterdir()) == []


def test_paths_after_double_dash_stay_in_argv(tmp_path: Path) -> None:
    before = _paths(40_000)
    argv = [*PREFIX, "-q", *before, "--", "tests/test_tail.py"]
    result = runtime_temp.pytest_argfile_argv(argv, tmp_path, pytest_version="9.1.1")
    assert result == [*PREFIX, "-q", f"@{tmp_path / 'a.args'}", "--", "tests/test_tail.py"]
    assert (tmp_path / "a.args").read_text(encoding="utf-8").splitlines() == before


def test_existing_argfile_is_never_overwritten(tmp_path: Path) -> None:
    (tmp_path / "a.args").write_text("keep\n", encoding="utf-8")
    argv = _row(_paths(40_000), tmp_path)
    result = runtime_temp.pytest_argfile_argv(argv, tmp_path, pytest_version="9.1.1")
    assert f"@{tmp_path / 'a1.args'}" in result
    assert (tmp_path / "a.args").read_text(encoding="utf-8") == "keep\n"


def test_non_pytest_argv_is_unchanged(tmp_path: Path) -> None:
    argv = [r"C:\Python\python.exe", "-m", "mypy", *_paths(40_000)]
    assert runtime_temp.pytest_argfile_argv(argv, tmp_path, pytest_version="9.1.1") == argv
    assert list(tmp_path.iterdir()) == []
