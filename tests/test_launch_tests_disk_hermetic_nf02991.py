"""NF-2026-02991: launch-path tests do not depend on the host's real free disk.

``launch_preflight.disk_space_refusal`` probes the free space of the host's
worktree volume, so a test that drove the launch path failed with
``disk_space_low`` on a nearly full developer disk.  ``tests/conftest.py`` stubs
it to ``None`` for every test except the module that tests the real refusal
(``tests/test_quarantine_ttl_disk_guard_nf02726.py``).
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from aiworkhub import launch_preflight

GIB = 1024**3
EXEMPT_MODULE = "test_quarantine_ttl_disk_guard_nf02726"


def _nearly_full(_path: Any) -> Any:
    total, free = 100 * GIB, 1 * GIB  # free is far below max(5 GiB, 5% of total)
    return SimpleNamespace(total=total, used=total - free, free=free)


def test_ordinary_test_sees_the_stub_even_when_the_disk_is_nearly_full(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(launch_preflight.shutil, "disk_usage", _nearly_full)
    assert _nearly_full(tmp_path).free < launch_preflight.DISK_SPACE_FLOOR_BYTES

    assert hasattr(launch_preflight.disk_space_refusal, "__wrapped__")
    assert launch_preflight.disk_space_refusal(tmp_path) is None
    # The launch path (what ProcessManager._launch_isolated runs) is unaffected.
    assert launch_preflight.launch_refusal(tmp_path, {}) is None
    launch_preflight.refuse_unwinnable_launch(tmp_path, {}, RuntimeError)


def test_the_stub_wraps_the_real_refusal_which_still_refuses_a_full_disk(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    real = launch_preflight.disk_space_refusal.__wrapped__  # type: ignore[attr-defined]
    monkeypatch.setattr(launch_preflight.shutil, "disk_usage", _nearly_full)
    reason = real(tmp_path)
    assert reason is not None
    assert reason.startswith(f"{launch_preflight.DISK_SPACE_LOW}:")


def test_the_nf02726_module_is_exempt_and_sees_the_real_function(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    disk_floor_stub_control: Any,
) -> None:
    install, exempt = disk_floor_stub_control
    assert exempt == {EXEMPT_MODULE}
    assert (Path(__file__).parent / f"{EXEMPT_MODULE}.py").is_file()

    real = launch_preflight.disk_space_refusal.__wrapped__  # type: ignore[attr-defined]
    monkeypatch.setattr(launch_preflight, "disk_space_refusal", real)
    monkeypatch.setattr(launch_preflight.shutil, "disk_usage", _nearly_full)

    # Exempt module (bare or dotted name): nothing is installed, the real function refuses.
    for name in (EXEMPT_MODULE, f"tests.{EXEMPT_MODULE}"):
        assert install(monkeypatch, name) is False
        assert launch_preflight.disk_space_refusal is real
        refusal = launch_preflight.launch_refusal(tmp_path, {})
        assert refusal is not None and refusal.startswith("disk_space_low:")

    # Any other module gets the stub, with the same low-disk probe in place.
    assert install(monkeypatch, "test_launch_tests_disk_hermetic_nf02991") is True
    assert launch_preflight.disk_space_refusal is not real
    assert launch_preflight.launch_refusal(tmp_path, {}) is None
