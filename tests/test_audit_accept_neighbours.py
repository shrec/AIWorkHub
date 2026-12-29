"""Audit of the accept stage's neighbour-test selection and run (AUDIT_ACCEPT_NEIGHBOURS).

Every ``xfail`` below is a defect proven by a test that asserts the CORRECT behaviour and
fails today with ``AssertionError``; the passing control beside it uses the same setup helper
with an input that already works. When a defect is fixed its xfail turns into a strict XPASS
failure, which is the signal to delete the marker. Production code is unchanged.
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


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason=(
        "AUDIT high src/aiworkhub/neighbour_select.py:474-478 the NF-2026-02951 filter tests "
        "(candidate_root / entry).exists() for EVERY entry, so a native-test: token (not a "
        "file) always lands in absent_in_tree; a C-only change then selects no neighbour at "
        "all and run_finalization_neighbours returns None. Called by "
        "process_launcher_validation.py:1600 and process_launcher_accept_review.py:7318, "
        "both with candidate_root set."
    ),
)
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


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason=(
        "AUDIT high src/aiworkhub/neighbour_select.py:474-478 same filter: the native-refused: "
        "entry that native_test_impact._merged puts in the contract tier so that the budget "
        "cannot defer the refusal is dropped as absent_in_tree, so a malformed native "
        "declaration stops refusing the accept. Called by "
        "process_launcher_validation.py:1600 (candidate_root=snapshot.path)."
    ),
)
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
@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason=(
        "AUDIT medium src/aiworkhub/neighbour_select.py:1037-1044 (also :615-618, :921-927 "
        "and accept_neighbour_tests.py:465-475) the declared names come from the loose "
        "card_contract_advice._command_names, which ignores -k, so a card that declares "
        "'pytest <file> -k x' excuses a direct importer, the contract gate or an invariant "
        "from the neighbour run although the declared run executes only part of it; "
        "_pytest_whole_files is the strict owner and primary/budget already use it. A bare "
        "'::node' is not claimed: tests/test_accept_neighbour_tests_nf01814.py:41-48 asserts "
        "it excuses the file. Called by process_launcher_accept_review.py:7318 with the "
        "card's declared commands."
    ),
)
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


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason=(
        "AUDIT medium src/aiworkhub/accept_neighbour_tests.py:1482,1523 (command rebuilt at "
        "neighbour_runner.py:110,363) full_commands is the string neighbour_command built "
        "BEFORE the host-slot wait, while _run_selection rebuilds it after it; the xdist "
        "width in '-n N' is re-sampled from host load, so one different sample makes "
        "ran[0] in full_commands false, the NF-2026-02637 retry is skipped and a good change "
        "with one pytest exit-5 glitch is refused. Called by "
        "process_launcher_validation.py:1600."
    ),
)
def test_zero_collection_retry_runs_when_the_width_is_resampled(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    record, commands, _asked = _finalize_zero_collection(tmp_path, monkeypatch, [3, 2])
    assert record is not None and record["passed"] is True
    assert neighbours.ZERO_COLLECTION_RETRIED_KEY in record
    assert len(commands) == 2


# --- defect 4: tests/ is walked and read twice per selection ---------------------------


def _count_test_walks(
    root: Path, monkeypatch: pytest.MonkeyPatch, changed: list[str]
) -> int:
    walked: list[str] = []
    real = neighbours._tree_files

    def counting(base: Path, relative_top: str, keep: Any, *, bounded: bool = True) -> Any:
        walked.append(relative_top)
        return real(base, relative_top, keep, bounded=bounded)

    monkeypatch.setattr(neighbours, "_tree_files", counting)
    neighbours.select_neighbour_tests(root, changed, [])
    return walked.count("tests")


def test_control_a_data_file_change_walks_tests_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _audit_repo(tmp_path)
    assert _count_test_walks(tmp_path, monkeypatch, ["data/audit.json"]) == 1


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason=(
        "AUDIT low src/aiworkhub/neighbour_select.py:927 and :1042 _with_referencing walks "
        "tests/ bounded and _direct_importers walks it again unbounded, and each file is read "
        "twice (_read_test, direct_bindings): two scandir+stat passes over ~2000 files per "
        "selection where one pass filtered by size is enough. Called by "
        "process_launcher_accept_review.py:7318 and process_launcher_validation.py:1600."
    ),
)
def test_a_source_change_walks_tests_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _audit_repo(tmp_path)
    assert _count_test_walks(tmp_path, monkeypatch, [_MOD]) == 1


# --- defect 5: a declared directory run excuses the gate but not the invariants --------


def test_control_declared_directory_run_excuses_the_contract_gate(tmp_path: Path) -> None:
    _audit_repo(tmp_path)
    selection = _select_audit(tmp_path, _DIRECTORY)
    assert _GATE not in selection.tests
    assert _USERS not in selection.tests


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason=(
        "AUDIT low src/aiworkhub/accept_neighbour_tests.py:465-475 _with_invariants tests "
        "'test not in named' (exact string) where every other tier uses _advice._covers, so "
        "'pytest tests' already runs the invariant files and they are run a second time in "
        "the neighbour stage. Called by neighbour_select.select_neighbour_tests, itself "
        "called by process_launcher_accept_review.py:7318."
    ),
)
def test_declared_directory_run_excuses_the_invariants(tmp_path: Path) -> None:
    _audit_repo(tmp_path)
    selection = _select_audit(tmp_path, _DIRECTORY)
    assert _RATCHET not in selection.tests
