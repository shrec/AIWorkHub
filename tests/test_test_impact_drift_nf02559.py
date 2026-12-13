"""NF-2026-02559: drift since recording is classified function-level, like a change.

One fixture repository is recorded once by a real ``pytest -p aiworkhub.test_impact_recorder``
child run: ``app.mod`` holds ``used`` (run by test_used), ``unused`` (run by no test) and
``boot`` (called by the module body, so mod.py is an import-time file), and
``tests/conftest.py`` imports it. Before this card any drift of mod.py since the recording
selected every test under ``tests/``. Each test installs the recorded map in a
byte-identical copy, commits a drift after the recording and selects against ``HEAD`` with
no change at all.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

import test_test_impact_blind_spots_nf02219 as blind
from test_test_impact_nf02054 import (
    _INI,
    _MAP,
    _edit,
    _git,
    _install_map,
    _make_repo,
    _record,
    _selected,
    tis,
)

_MOD = "src/app/mod.py"
_TREE = {
    **_INI,
    _MOD: (
        "def used():\n    return 1\n\n\n"
        "def unused():\n    return 2\n\n\n"
        "def boot():\n    return 3\n\n\n"
        "VALUE = boot()\n"
    ),
    "src/app/side.py": "def side():\n    return 4\n",
    "tests/conftest.py": "from app import mod  # noqa: F401\n",
    "tests/test_used.py": "from app import mod\n\n\ndef test_used():\n    assert mod.used() == 1\n",
    "tests/test_side.py": "from app import side\n\n\ndef test_side():\n    assert side.side() == 4\n",
    "tests/test_plain.py": "def test_plain():\n    assert True\n",
}
USED = "tests/test_used.py::test_used"
TEST_FILES = ("tests/test_plain.py", "tests/test_side.py", "tests/test_used.py")
BODY_DRIFT = {USED: (f"drift:executes:{_MOD}::used",)}


@pytest.fixture(scope="module")
def drift_recording(tmp_path_factory: pytest.TempPathFactory) -> dict[str, Any]:
    repo = _make_repo(tmp_path_factory.mktemp("impact_drift") / "repo", _TREE)
    payload = _record(repo, "0")
    return {"map": payload, "head": _git(repo, "rev-parse", "HEAD").strip()}


@pytest.fixture
def drift_repo(drift_recording: dict[str, Any], tmp_path: Path) -> Path:
    return _install_map(tmp_path / "repo", _TREE, drift_recording["map"])


def _drift(repo: Path, old: str, new: str, path: str = _MOD) -> None:
    """Commit an edit after the recording: the map's digest of ``path`` is then stale."""
    _edit(repo, path, old, new)
    _git(repo, "add", "--", path)
    _git(repo, "commit", "-q", "-m", f"after the recording: {new.strip()}")


def _rewrite_map(repo: Path, change: Callable[[dict[str, Any]], None]) -> None:
    target = repo / _MAP
    payload = json.loads(target.read_bytes())
    change(payload)
    target.write_bytes(json.dumps(payload).encode())


def _whole_directory(reason: str) -> dict[str, tuple[str, ...]]:
    """Every test under tests/ through the conftest, and test_used as a direct importer."""
    via = f"conftest:tests/conftest.py:{reason}"
    expected: dict[str, tuple[str, ...]] = {path: (via,) for path in TEST_FILES}
    expected["tests/test_used.py"] = (via, reason)
    return expected


def test_the_recorder_writes_the_commit_its_tree_had_checked_out(
    drift_recording: dict[str, Any], drift_repo: Path
) -> None:
    payload = json.loads(drift_recording["map"])
    assert payload["schema_id"] == tis.SCHEMA_ID
    assert payload[tis.RECORDED_COMMIT_KEY] == drift_recording["head"]
    # The copy is byte-identical, commit oid included, so it holds the recorded commit.
    assert _git(drift_repo, "rev-parse", "HEAD").strip() == drift_recording["head"]
    # Preconditions of the fixture: boot ran at import time, used only inside test_used.
    assert f"{_MOD}::boot" in payload["import_time"]
    used = {payload["objects"][index] for index in payload["tests"][USED]["code"]}
    assert f"{_MOD}::used" in used


def test_no_drift_and_no_change_selects_nothing(drift_repo: Path) -> None:
    assert _selected(drift_repo) == {}


@pytest.mark.parametrize(
    ("old", "new", "expected"),
    [
        ("    return 1\n", "    return 1 + 0\n", BODY_DRIFT),
        ("    return 2\n", "    value = 2\n    return value\n", {}),
    ],
    ids=["executed_function", "function_no_test_executed"],
)
def test_a_body_only_drift_selects_only_the_tests_that_executed_the_function(
    drift_repo: Path, old: str, new: str, expected: dict[str, tuple[str, ...]]
) -> None:
    _drift(drift_repo, old, new)
    # Not the conftest directory: a body that does not run at import cannot break importing it.
    assert _selected(drift_repo) == expected


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ("VALUE = boot()\n", "LIMIT = 9\nVALUE = boot()\n"),
        ("def unused():", "def unused(spare=None):"),
        ("    return 3\n", "    return 3 + 0\n"),  # the body of a function run at import time
    ],
    ids=["module_constant", "def_line", "import_time_body"],
)
def test_a_module_level_drift_of_an_import_time_file_selects_importers_and_the_conftest_directory(
    drift_repo: Path, old: str, new: str
) -> None:
    _drift(drift_repo, old, new)
    assert _selected(drift_repo) == _whole_directory(f"drift:imports:{_MOD}")


def test_an_unlocatable_recorded_digest_stays_stale(drift_repo: Path) -> None:
    _rewrite_map(drift_repo, lambda payload: payload["digests"].__setitem__(_MOD, "0" * 64))
    assert _selected(drift_repo) == _whole_directory(f"stale:{_MOD}")


@pytest.mark.parametrize("recorded_commit", ["absent", "head", "malformed"])
def test_without_a_usable_recorded_commit_the_history_walk_locates_the_recording(
    drift_repo: Path, recorded_commit: str
) -> None:
    _drift(drift_repo, "    return 1\n", "    return 1 + 0\n")
    _drift(drift_repo, "    return 1 + 0\n", "    return 0 + 1\n")
    head = _git(drift_repo, "rev-parse", "HEAD").strip()

    def change(payload: dict[str, Any]) -> None:
        if recorded_commit == "absent":  # a v2 map written before this card
            payload.pop(tis.RECORDED_COMMIT_KEY)
        elif recorded_commit == "head":  # a commit whose blob lacks the recorded digest
            payload[tis.RECORDED_COMMIT_KEY] = head
        else:  # never handed to git
            payload[tis.RECORDED_COMMIT_KEY] = "--output=injected"

    _rewrite_map(drift_repo, change)
    assert _selected(drift_repo) == BODY_DRIFT


def test_a_git_error_while_locating_falls_back_to_stale(
    drift_repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _drift(drift_repo, "    return 1\n", "    return 1 + 0\n")
    _rewrite_map(drift_repo, lambda payload: payload.pop(tis.RECORDED_COMMIT_KEY))
    real = tis._git

    def failing(root: Path, args: list[str], data: bytes | None = None) -> bytes:
        if args[0] == "log":
            raise tis.SelectionError("git_failed:log:128:injected")
        return real(root, args, data)

    monkeypatch.setattr(tis, "_git", failing)
    assert _selected(drift_repo) == _whole_directory(f"stale:{_MOD}")


def test_a_real_change_keeps_its_change_reasons(drift_repo: Path) -> None:
    _edit(drift_repo, _MOD, "    return 1\n", "    return 1 + 0\n")
    assert _selected(drift_repo) == {USED: (f"executes:{_MOD}::used",)}
    # A bare call is no plain rebinding (NF-2026-02542), so every importer is selected.
    _edit(drift_repo, _MOD, "VALUE = boot()\n", "boot()\nVALUE = boot()\n")
    assert _selected(drift_repo) == _whole_directory(f"imports:{_MOD}") | {
        "tests/test_used.py": (
            f"conftest:tests/conftest.py:imports:{_MOD}",
            f"executes:{_MOD}::used",
            f"imports:{_MOD}",
        )
    }


def test_a_drift_without_a_change_still_selects_the_dynamic_import_tests(
    tmp_path_factory: pytest.TempPathFactory, tmp_path: Path
) -> None:
    # NF-2026-02219: no diff proves a dynamic importer unaffected, so any drift selects it.
    recorded = _make_repo(tmp_path_factory.mktemp("impact_drift_dyn") / "repo", blind._TREE)
    repo = _install_map(tmp_path / "repo", blind._TREE, _record(recorded, "0"))
    _drift(repo, "    return 1\n", "    return 1 + 0\n", "src/app/core.py")
    selected = _selected(repo)
    for path in blind.DYNAMIC:
        assert f"dynamic_import:{path}" in selected.get(path, ()), path
