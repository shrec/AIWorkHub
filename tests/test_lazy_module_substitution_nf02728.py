"""NF-2026-02728: a deferred module created by ``import aiworkhub.server`` survives
a later replacement of its ``sys.modules`` entry.

``server.py`` creates every aiworkhub submodule imported while its body runs
through ``_SerializedLazyLoader``.  CPython's ``_LazyModule`` refuses to load
once ``sys.modules[name]`` is another object ("module object for
'aiworkhub.dashboard' substituted in sys.modules during a lazy load"), so any
earlier test that popped/reimported or setitem-replaced ``aiworkhub.dashboard``
made ``tests/test_dashboard.py`` fail to collect.  An eagerly imported module
keeps working after such a replacement; the deferred one must too.

Each scenario runs in a fresh interpreter so the lazy module is genuinely the
one ``import aiworkhub.server`` created, whatever this pytest process imported.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

_REPO = Path(__file__).resolve().parents[1]
_SRC = _REPO / "src"

_SCRIPT = r'''
import importlib
import importlib.util
import sys
import types

sys.path.insert(0, sys.argv[1])
mode = sys.argv[2]
name = "aiworkhub.dashboard"

import aiworkhub.server  # noqa: E402,F401

lazy = sys.modules.get(name)
# Never a vacuous pass: the scenario needs the lazy object server.py made.
if not isinstance(lazy, importlib.util._LazyModule):
    print("precondition_failed:not_lazy:" + type(lazy).__name__)
    sys.exit(3)

if mode == "plain":
    assert lazy.DashboardProvider.__name__ == "DashboardProvider"
    assert sys.modules[name] is lazy
    assert type(lazy) is types.ModuleType, type(lazy)
elif mode == "setitem":
    replacement = types.ModuleType(name)
    sys.modules[name] = replacement
    assert lazy.DashboardProvider.__name__ == "DashboardProvider"
    # The stale object loaded into itself and never touched the replacement.
    assert sys.modules[name] is replacement
    assert not hasattr(replacement, "DashboardProvider")
    assert type(lazy) is types.ModuleType, type(lazy)
elif mode == "reimport":
    sys.modules.pop(name)
    fresh = importlib.import_module(name)
    assert fresh is not lazy
    assert lazy.DashboardProvider.__name__ == "DashboardProvider"
    assert sys.modules[name] is fresh
    assert type(lazy) is types.ModuleType, type(lazy)
elif mode == "retry":
    import pathlib
    from importlib.machinery import SourceFileLoader

    path = pathlib.Path(sys.argv[3]) / "nf02728_flaky.py"
    path.write_text(
        "import pathlib\n"
        "_marker = pathlib.Path(__file__).with_suffix('.ran')\n"
        "_first = not _marker.exists()\n"
        "_marker.write_text('1')\n"
        "VALUE = 1 if _first else 2\n"
        "if _first:\n"
        "    raise RuntimeError('first run')\n",
        encoding="utf-8",
    )
    real = SourceFileLoader("nf02728_flaky", str(path))
    spec = importlib.util.spec_from_file_location(
        "nf02728_flaky", path, loader=aiworkhub.server._SerializedLazyLoader(real)
    )
    flaky = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(flaky)
    try:
        flaky.VALUE
    except RuntimeError:
        pass
    else:
        raise AssertionError("the first execution must fail")
    # The failed run's VALUE = 1 must not survive as a caller assignment.
    assert flaky.VALUE == 2, flaky.VALUE
else:
    print("unknown_mode:" + mode)
    sys.exit(4)
print("ok:" + mode)
'''


def _run(mode: str, *extra: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-c", _SCRIPT, str(_SRC), mode, *extra],
        cwd=str(_REPO),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=600,
        check=False,
    )


@pytest.mark.parametrize("mode", ["plain", "setitem", "reimport"])
def test_lazy_module_loads_after_sys_modules_substitution(mode: str) -> None:
    completed = _run(mode)
    assert completed.returncode == 0, (
        f"mode={mode} rc={completed.returncode}\n"
        f"stdout:\n{completed.stdout[-2000:]}\nstderr:\n{completed.stderr[-4000:]}"
    )
    assert completed.stdout.strip().splitlines()[-1] == f"ok:{mode}"


def test_substitution_error_is_not_raised_by_the_deferred_loader() -> None:
    completed = _run("setitem")
    # Absence of the message counts only once the scenario itself ran to the end.
    assert completed.stdout.strip().splitlines()[-1:] == ["ok:setitem"], completed.stderr[-4000:]
    assert "substituted in sys.modules during a lazy load" not in completed.stderr


def test_failed_deferred_execution_keeps_no_partial_globals(tmp_path: Path) -> None:
    # A first execution that fails after binding VALUE = 1 must not leave that
    # value behind to override the retry's VALUE = 2.
    completed = _run("retry", str(tmp_path))
    assert completed.returncode == 0, (
        f"rc={completed.returncode}\nstdout:\n{completed.stdout[-2000:]}\n"
        f"stderr:\n{completed.stderr[-4000:]}"
    )
    assert completed.stdout.strip().splitlines()[-1:] == ["ok:retry"]
