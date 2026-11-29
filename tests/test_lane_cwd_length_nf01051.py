"""NF-2026-01051: process-spawning tests never use the drive root as their cwd.

Measured in the Windows AppContainer validation lane: the container SID cannot
open the drive root, so ``subprocess`` with the drive root as cwd fails inside
``_winapi.CreateProcess`` with NotADirectoryError [WinError 267], and node's
``realpathSync`` walking every ancestor up to the drive root fails with a
``node:fs`` error. tmp_path itself (about 168 characters) is a valid spawn cwd;
path length is not the cause.

These checks parse the two neighbour test modules instead of importing them, so
they run on every host and do not depend on pytest's test-module import mode.
"""

from __future__ import annotations

import ast
import os
from pathlib import Path

from aiworkhub import worker_supervisor

_TESTS = Path(__file__).resolve().parent
_SUPERVISOR_TESTS = _TESTS / "test_worker_supervisor.py"
_OPENCODE_TESTS = _TESTS / "test_opencode_workforce_integration.py"


def _tree(path: Path) -> ast.Module:
    return ast.parse(path.read_text(encoding="utf-8"), filename=str(path))


def _function(tree: ast.Module, name: str) -> ast.FunctionDef:
    for node in tree.body:
        if isinstance(node, ast.FunctionDef) and node.name == name:
            return node
    raise AssertionError(f"{name} not found")


def _is_drive_root(value: str) -> bool:
    path = Path(value)
    return value in {"/", "\\"} or (path.is_absolute() and path.parent == path)


def _cwd_keywords(tree: ast.AST) -> list[ast.keyword]:
    return [
        keyword
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        for keyword in node.keywords
        if keyword.arg == "cwd"
    ]


def test_supervisor_tests_pass_no_drive_root_cwd():
    """Regression: ``_run_supervisor`` and three Popen sites used ``cwd="/"``."""

    roots = [
        keyword.lineno
        for keyword in _cwd_keywords(_tree(_SUPERVISOR_TESTS))
        if isinstance(keyword.value, ast.Constant)
        and isinstance(keyword.value.value, str)
        and _is_drive_root(keyword.value.value)
    ]
    assert roots == [], f"drive-root cwd at lines {roots}"


def test_run_supervisor_uses_the_readable_package_root():
    tree = _tree(_SUPERVISOR_TESTS)
    cwds = _cwd_keywords(_function(tree, "_run_supervisor"))
    assert len(cwds) == 1
    assert isinstance(cwds[0].value, ast.Name)
    assert cwds[0].value.id == "SUPERVISOR_CALLER_CWD"

    package_root = Path(worker_supervisor.__file__).resolve().parent
    assert package_root.is_dir()
    assert not _is_drive_root(str(package_root))
    assert os.access(package_root, os.R_OK)


def test_extension_driver_runs_node_without_realpath_through_the_drive_root():
    driver = _function(_tree(_OPENCODE_TESTS), "_drive_extension_internals")
    argvs = [
        node.args[0]
        for node in ast.walk(driver)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "run"
        and node.args
        and isinstance(node.args[0], ast.List)
    ]
    assert len(argvs) == 1
    flags = [
        element.value
        for element in argvs[0].elts
        if isinstance(element, ast.Constant) and isinstance(element.value, str)
    ]
    assert flags == ["--preserve-symlinks", "--preserve-symlinks-main"]
