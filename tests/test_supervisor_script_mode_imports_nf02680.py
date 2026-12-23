"""NF-2026-02680: the supervisor's AppContainer siblings import in direct-script mode.

worker_supervisor.py runs as a plain script, so a sibling it reaches is loaded as a
top-level module and a bare relative import raises "attempted relative import with no
known parent package" -- every AppContainer worker launch then died at child_spawn.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

PACKAGE = Path(__file__).resolve().parents[1] / "src" / "aiworkhub"
# worker_supervisor's top-level imports and what windows_appcontainer loads on the
# launch path (toolchain grants, ninja/llvm refusals, native toolchain roots).
SCRIPT_MODE_SIBLINGS = (
    "appcontainer_loopback_relay",
    "windows_appcontainer",
    "toolchain_grants",
    "windows_build_env",
    "worker_workspace_appcontainer_cmake",
    "validation_toolchains",
    "platform_io",
)
_PROBE = """
import importlib, sys
sys.path.insert(0, sys.argv[1])
failed = []
for name in sys.argv[2:]:
    try:
        importlib.import_module(name)
    except Exception as exc:
        failed.append(f"{name}: {type(exc).__name__}: {exc}")
print("\\n".join(failed))
"""


def test_supervisor_appcontainer_siblings_import_as_top_level_modules() -> None:
    result = subprocess.run(
        [sys.executable, "-I", "-c", _PROBE, str(PACKAGE), *SCRIPT_MODE_SIBLINGS],
        capture_output=True,
        text=True,
        timeout=120,
        check=True,
    )
    assert result.stdout.strip() == ""


_SCRIPT_RUN = """
import runpy, sys
sys.argv = [sys.argv[1], "--help"]
try:
    runpy.run_path(sys.argv[0], run_name="__main__")
except SystemExit as exc:
    print(exc.code, "windows_appcontainer" in sys.modules, "aiworkhub.windows_appcontainer" in sys.modules)
"""


def test_supervisor_started_by_path_runs_the_package_module() -> None:
    """NF-2026-03085: an unguarded function-local ``from . import x`` anywhere on the
    launch path resolves, because nothing is loaded as a top-level sibling."""
    result = subprocess.run(
        [sys.executable, "-I", "-c", _SCRIPT_RUN, str(PACKAGE / "worker_supervisor.py")],
        capture_output=True,
        text=True,
        timeout=120,
        check=True,
    )
    assert result.stdout.splitlines()[-1] == "0 False True"
