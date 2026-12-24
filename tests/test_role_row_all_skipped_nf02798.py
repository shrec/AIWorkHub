"""NF-2026-02798: launch preflight refuses a role row whose tests all skip on this host.

A regression-role row naming POSIX-only tests skipped all 36 tests on the Windows
host (passed=0, rc 0) and the behavioral gate failed the candidate only after a
full provider run.  The probe runs ``pytest --setup-plan`` (which evaluates skip
markers without running test bodies) in a bounded subprocess on a real tmp repo.
"""
from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

_SRC = Path(__file__).resolve().parents[1] / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from aiworkhub import launch_preflight, validation_skip_probe  # noqa: E402

PYTEST_ROW = "python -m pytest -q tests/test_{name}.py"

SKIPPED_BODY = (
    "import pytest\n\n\n"
    '@pytest.mark.skipif(True, reason="posix only host skip")\n'
    "def test_one():\n    assert True\n\n\n"
    '@pytest.mark.skip(reason="posix only host skip")\n'
    "def test_two():\n    assert True\n"
)
MIXED_BODY = (
    "import pytest\n\n\n"
    '@pytest.mark.skip(reason="posix only host skip")\n'
    "def test_skipped():\n    assert True\n\n\n"
    "def test_runs():\n    assert True\n"
)


@pytest.fixture(autouse=True)
def _ample_disk(monkeypatch: pytest.MonkeyPatch) -> None:
    ample = SimpleNamespace(total=1 << 40, used=0, free=1 << 40)
    monkeypatch.setattr(launch_preflight.shutil, "disk_usage", lambda _path: ample)


def _write(root: Path, name: str, body: str) -> None:
    target = root / "tests" / f"test_{name}.py"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(body, encoding="utf-8")


def _card(
    rows: list[str], roles: list[str] | None, outputs: tuple[str, ...] = ("out/B.txt",)
) -> dict[str, Any]:
    card: dict[str, Any] = {
        "task_id": "B",
        "allowed_writes": list(outputs),
        "required_outputs": list(outputs),
        "validation": rows,
    }
    if roles is not None:
        card["validation_roles"] = roles
    return card


def test_all_skipped_role_row_is_refused_naming_row_and_role(tmp_path: Path) -> None:
    _write(tmp_path, "mixed", MIXED_BODY)
    _write(tmp_path, "skipped", SKIPPED_BODY)
    card = _card(
        [PYTEST_ROW.format(name="mixed"), PYTEST_ROW.format(name="skipped")],
        ["reproduction", "regression"],
    )
    refusal = validation_skip_probe.role_row_all_skipped_refusal(tmp_path, card)
    assert refusal is not None
    assert refusal.startswith("role_row_all_skipped:row=1,role=regression,reason=")
    assert "posix only host skip" in refusal
    assert launch_preflight.launch_refusal(tmp_path, card) == refusal


def test_combined_role_is_named_whole(tmp_path: Path) -> None:
    _write(tmp_path, "skipped", SKIPPED_BODY)
    card = _card([PYTEST_ROW.format(name="skipped")], ["reproduction+regression"])
    refusal = launch_preflight.launch_refusal(tmp_path, card)
    assert refusal is not None
    assert refusal.startswith("role_row_all_skipped:row=0,role=reproduction+regression,")


def test_row_with_a_non_skipped_test_launches(tmp_path: Path) -> None:
    _write(tmp_path, "mixed", MIXED_BODY)
    card = _card([PYTEST_ROW.format(name="mixed")], ["regression"])
    assert validation_skip_probe.role_row_all_skipped_refusal(tmp_path, card) is None
    assert launch_preflight.launch_refusal(tmp_path, card) is None


@pytest.mark.parametrize("roles", [None, [""], ["generic"]])
def test_row_without_a_role_launches(tmp_path: Path, roles: list[str] | None) -> None:
    _write(tmp_path, "skipped", SKIPPED_BODY)
    card = _card([PYTEST_ROW.format(name="skipped")], roles)
    assert launch_preflight.launch_refusal(tmp_path, card) is None


def test_row_naming_a_not_yet_existing_test_file_launches(tmp_path: Path) -> None:
    card = _card(
        [PYTEST_ROW.format(name="new")], ["regression"], outputs=("tests/test_new.py",)
    )
    assert launch_preflight.launch_refusal(tmp_path, card) is None


def test_non_pytest_row_is_unaffected(tmp_path: Path) -> None:
    card = _card(["python --version"], ["regression"])
    assert validation_skip_probe.role_row_all_skipped_refusal(tmp_path, card) is None


def test_probe_timeout_fails_open(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _write(tmp_path, "skipped", SKIPPED_BODY)
    monkeypatch.setattr(validation_skip_probe, "PROBE_TIMEOUT_SECONDS", 0.001)
    card = _card([PYTEST_ROW.format(name="skipped")], ["regression"])
    assert validation_skip_probe.role_row_all_skipped_refusal(tmp_path, card) is None


def test_probe_error_fails_open(tmp_path: Path) -> None:
    _write(tmp_path, "broken", "# skip\ndef test_x(:\n")
    card = _card([PYTEST_ROW.format(name="broken")], ["regression"])
    assert validation_skip_probe.role_row_all_skipped_refusal(tmp_path, card) is None


PLAIN_BODY = "def test_one():\n    assert True\n"
MODULE_SKIP = 'import pytest\n\npytestmark = pytest.mark.skipif(True, reason="x")\n\n\n'


@pytest.mark.parametrize(
    ("bodies", "row", "probed"),
    [
        ([PLAIN_BODY], "python -m pytest -q tests/test_f0.py", False),
        # One runnable file is enough: the other may skip whole.
        ([SKIPPED_BODY, PLAIN_BODY], "python -m pytest -q tests/test_f0.py tests/test_f1.py", False),
        ([SKIPPED_BODY], "python -m pytest -q tests/test_f0.py", True),
        ([MODULE_SKIP + PLAIN_BODY * 9], "python -m pytest -q tests/test_f0.py", True),
        # A node id selects part of the file, so the counts prove nothing.
        ([SKIPPED_BODY + PLAIN_BODY * 9], "python -m pytest -q tests/test_f0.py::test_two", True),
    ],
)
def test_pytest_starts_only_when_the_files_may_all_skip(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    bodies: list[str],
    row: str,
    probed: bool,
) -> None:
    for index, body in enumerate(bodies):
        _write(tmp_path, f"f{index}", body)
    started: list[list[str]] = []
    monkeypatch.setattr(
        validation_skip_probe, "_run_pytest", lambda _cwd, arguments: started.append(arguments)
    )
    card = _card([row], ["regression"])
    assert validation_skip_probe.role_row_all_skipped_refusal(tmp_path, card) is None
    assert bool(started) is probed
