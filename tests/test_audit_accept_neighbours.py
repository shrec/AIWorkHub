"""Audit of the accept stage's neighbour-test selection and run (AUDIT_ACCEPT_NEIGHBOURS).

Each test pins the CORRECT behaviour of one defect the audit found. The fixes are in
place, so these pass; a passing control beside a defect uses the same setup helper with
an input that already worked.
"""

from __future__ import annotations

import contextlib
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Iterator

import pytest

from aiworkhub import accept_neighbour_tests as neighbours
from aiworkhub import native_test_impact as native
from aiworkhub.repository_state import PROJECT_MANIFEST_REL
from aiworkhub.worker_workspace import WorkspaceError


def _write(root: Path, relative: str, text: str) -> None:
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


# --- defect 1: native entries are dropped by the absent-in-tree filter -----------------

_FULL = "ctest --test-dir build --output-on-failure"
_TARGET = _FULL + " -R ^{target}$"
_DECLARED = {"full_test_command": _FULL, "target_test_command": _TARGET}
_C_SOURCE = "src/text.c"


def _native_repo(root: Path, section: Any = None) -> None:
    sources = ("tests/test_text.c", _C_SOURCE)
    _write(root, _C_SOURCE, "int len(const char *s) { return 1; }\n")
    _write(root, "tests/test_text.c", "int main(void) { return 0; }\n")
    rows = [
        {
            "directory": str(root / "build"),
            "file": str(root / source),
            "arguments": ["cc", "-c", str(root / source)],
            "output": f"CMakeFiles/test_text.dir/{source}.o",
        }
        for source in sources
    ]
    _write(root, "build/compile_commands.json", json.dumps(rows))
    manifest = {native.DECLARATION_KEY: _DECLARED if section is None else section}
    _write(root, PROJECT_MANIFEST_REL.as_posix(), json.dumps(manifest))


def _select_native(root: Path, candidate_root: Path | None) -> Any:
    return neighbours.select_neighbour_tests(
        root, [_C_SOURCE], [], candidate_root=candidate_root
    )


def _native_entries(selection: Any, prefix: str) -> list[str]:
    return [entry for entry in selection.tests if entry.startswith(prefix)]


def test_control_native_entry_is_selected_without_a_candidate_tree(tmp_path: Path) -> None:
    _native_repo(tmp_path)
    selection = _select_native(tmp_path, None)
    assert _native_entries(selection, native.ENTRY_PREFIX)
    assert selection.absent_in_tree == ()


def test_native_entry_survives_the_absent_in_tree_filter(tmp_path: Path) -> None:
    _native_repo(tmp_path)
    selection = _select_native(tmp_path, tmp_path)  # identical trees: nothing is absent
    assert _native_entries(selection, native.ENTRY_PREFIX)
    assert selection.absent_in_tree == ()


def test_control_refused_native_entry_is_selected_without_a_candidate_tree(
    tmp_path: Path,
) -> None:
    _native_repo(tmp_path, {**_DECLARED, "typo": 1})  # a malformed declaration
    selection = _select_native(tmp_path, None)
    assert _native_entries(selection, native.REFUSED_PREFIX)


def test_refused_native_entry_survives_the_absent_in_tree_filter(tmp_path: Path) -> None:
    _native_repo(tmp_path, {**_DECLARED, "typo": 1})
    selection = _select_native(tmp_path, tmp_path)
    assert _native_entries(selection, native.REFUSED_PREFIX)


# --- defect 2: a narrowed declared run excuses a file it never runs whole --------------

_MOD = "src/aiworkhub/audit_zz_mod.py"
_SERVER = "src/aiworkhub/server.py"
_USERS = "tests/test_audit_zz_users.py"
_RATCHET = "tests/test_module_size_ratchet.py"
_GATE = "tests/test_mcp_contract_gates.py"
_TWO_TESTS = "def test_one():\n    assert True\n\n\ndef test_two():\n    assert True\n"
_USERS_TEXT = "from aiworkhub import audit_zz_mod\n\n\n" + _TWO_TESTS.replace(
    "assert True", "assert audit_zz_mod", 1
)
_WHOLE = "python -m pytest {test} -q"
_KEYWORD = "python -m pytest {test} -k test_one -q"
_DIRECTORY = "python -m pytest tests -q"


def _audit_repo(root: Path) -> None:
    _write(root, _USERS, _USERS_TEXT)
    _write(root, _RATCHET, _TWO_TESTS)
    _write(root, _GATE, _TWO_TESTS)


def _select_audit(root: Path, declared: str | None) -> Any:
    commands = [] if declared is None else [declared]
    return neighbours.select_neighbour_tests(root, [_MOD, _SERVER], commands)


@pytest.mark.parametrize("test", [_USERS, _RATCHET, _GATE])
def test_control_whole_file_declared_run_excuses_the_file(tmp_path: Path, test: str) -> None:
    _audit_repo(tmp_path)
    assert test in _select_audit(tmp_path, None).tests
    assert test not in _select_audit(tmp_path, _WHOLE.format(test=test)).tests


@pytest.mark.parametrize("test", [_USERS, _RATCHET, _GATE])
def test_keyword_narrowed_declared_run_does_not_excuse_the_file(
    tmp_path: Path, test: str
) -> None:
    _audit_repo(tmp_path)
    selection = _select_audit(tmp_path, _KEYWORD.format(test=test))
    assert test in selection.tests


# --- defect 3: the zero-collection retry depends on a host-load sample -----------------

_WIDTH_PATHS = tuple(f"tests/test_audit_width_{index}.py" for index in range(3))
_WIDTH_SELECTION = neighbours.NeighbourSelection(
    tests=_WIDTH_PATHS, reason="", limit=12,
    production_paths=("src/aiworkhub/engine.py",), related_count=3,
)
_WIDTH_AUTHORITY = {
    "allowed_writes": ["src/aiworkhub/engine.py"], "validation": ["python -m pytest -q"],
}


def _width_row(code: int, tail: str) -> dict[str, Any]:
    return {
        "command": "python -m pytest -q", "returncode": code, "timed_out": False,
        "stdout_tail": tail, "stderr_tail": "",
    }


@contextlib.contextmanager
def _no_base(_workspace: Any, _card: Any) -> Iterator[Any]:
    raise WorkspaceError("neighbour_canonical_head_unavailable")
    yield  # pragma: no cover


def _finalize_zero_collection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, widths: list[int]
) -> tuple[dict[str, Any] | None, list[str], int]:
    """Zero-collection row first, green second; ``neighbour_width`` answers ``widths`` in turn."""
    asked: list[int] = []

    def width(_tests: Any) -> int:
        asked.append(1)
        return widths[min(len(asked), len(widths)) - 1]

    commands: list[str] = []
    outcomes = [[_width_row(5, "no tests ran in 0.02s")], [_width_row(0, "3 passed in 0.10s")]]

    def run(_ws: Any, authority: Any, _meta: Any) -> list[dict[str, Any]]:
        commands.append(authority["validation"][0])
        return outcomes[min(len(commands), len(outcomes)) - 1]

    monkeypatch.setattr(neighbours, "select_neighbour_tests", lambda *a, **k: _WIDTH_SELECTION)
    monkeypatch.setattr(neighbours, "base_commit_workspace", _no_base)
    monkeypatch.setattr(neighbours, "neighbour_width", width)
    workspace = SimpleNamespace(
        request_id="req-1", repo=tmp_path / "repo", base_oid="s" * 40,
        path=tmp_path / "snap", home=tmp_path / "snap-home",
    )
    record = neighbours.run_finalization_neighbours(
        tmp_path / "repo", ["src/aiworkhub/engine.py"], _WIDTH_AUTHORITY,
        ["python -m pytest -q"], run=run, workspace=workspace, route_metadata={},
        candidate_root=None,
    )
    return record, commands, len(asked)


def test_control_zero_collection_retry_runs_when_the_width_is_stable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    record, commands, _asked = _finalize_zero_collection(tmp_path, monkeypatch, [3, 3])
    assert record is not None and record["passed"] is True
    assert neighbours.ZERO_COLLECTION_RETRIED_KEY in record
    assert len(commands) == 2


def test_zero_collection_retry_runs_when_the_width_is_resampled(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    record, commands, _asked = _finalize_zero_collection(tmp_path, monkeypatch, [3, 2])
    assert record is not None and record["passed"] is True
    assert neighbours.ZERO_COLLECTION_RETRIED_KEY in record
    assert len(commands) == 2


# --- defect 5: a declared directory run excuses the gate but not the invariants --------


def test_control_declared_directory_run_excuses_the_contract_gate(tmp_path: Path) -> None:
    _audit_repo(tmp_path)
    selection = _select_audit(tmp_path, _DIRECTORY)
    assert _GATE not in selection.tests
    assert _USERS not in selection.tests


def test_declared_directory_run_excuses_the_invariants(tmp_path: Path) -> None:
    _audit_repo(tmp_path)
    selection = _select_audit(tmp_path, _DIRECTORY)
    assert _RATCHET not in selection.tests


# --- the declared run that names a file is the only excuse ----------------------------


_NARROWED_COMMANDS = (
    "python -m ruff check src tests",
    f"ruff check {_USERS}",
    "mypy tests",
    "python -m pytest tests -k x",
    f"python -m pytest tests --deselect {_USERS}",
    f"python -m pytest {_USERS}::test_one",
)
_WHOLE_RUNS = (f"python -m pytest {_USERS} -q", "python -m pytest tests -q")


@pytest.mark.parametrize("command", _NARROWED_COMMANDS)
def test_a_narrowed_or_non_pytest_command_does_not_excuse_the_importer(
    tmp_path: Path, command: str
) -> None:
    _audit_repo(tmp_path)
    assert _USERS in _select_audit(tmp_path, command).tests


@pytest.mark.parametrize("command", _WHOLE_RUNS)
def test_a_whole_file_or_folder_run_excuses_the_importer(
    tmp_path: Path, command: str
) -> None:
    _audit_repo(tmp_path)
    assert _USERS not in _select_audit(tmp_path, command).tests


# --- the width of the full run is not part of its identity ---------------------------


def test_width_free_key_ignores_a_nonzero_width_and_keeps_serial_apart() -> None:
    full = neighbours._width_free("python -m pytest -n 3 -rfEs a.py -q")
    assert full == neighbours._width_free("python -m pytest -n 2 -rfEs a.py -q")
    assert neighbours._width_free("python -m pytest -n 0 -rfEs a.py -q") != full
    assert neighbours._width_free("python -m pytest -n 3 -rfEs b.py -q") != full
