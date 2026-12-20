"""NF-2026-02909: first use of a deferred module never deadlocks with an import.

Measured on a live manager MCP child: the reconciler thread was importing
``review_orchestrator`` (so it held that module's import lock) and read an
attribute of a deferred module, while a tool thread executed deferred
``process_launcher``, whose body imports ``review_orchestrator``.  One shared
lock for every deferred execution made those two wait for each other forever and
every later tool call hang behind them.

Each scenario runs in a fresh interpreter, because a deadlocked import lock
cannot be released again.
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

_REPO = Path(__file__).resolve().parents[1]
_SRC = _REPO / "src"

# argv: src root, module dir, scenario, seconds a thread may take.
_CHILD = r'''
import importlib.util
import json
import os
import sys
import threading
import types
from importlib.machinery import SourceFileLoader

src, modules, scenario, limit = sys.argv[1:4] + [float(sys.argv[4])]
sys.path[:0] = [src, modules]
import aiworkhub.server as server


def defer(name):
    path = os.path.join(modules, name + ".py")
    spec = importlib.util.spec_from_file_location(
        name, path, loader=server._SerializedLazyLoader(SourceFileLoader(name, path))
    )
    sys.modules[name] = module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


if scenario == "product":
    # The two threads of the measured deadlock, on the real modules.
    launcher = sys.modules["aiworkhub.process_launcher"]
    assert isinstance(launcher, importlib.util._LazyModule), type(launcher)
    assert "aiworkhub.review_orchestrator" not in sys.modules
    start = threading.Barrier(2)

    def importer():
        start.wait()
        from aiworkhub import restart_recovery
        return callable(restart_recovery.mark_lost_workers)

    def toucher():
        start.wait()
        return callable(launcher.validate_workforce_identity)
else:
    sync = sys.modules["nf02909_sync"] = types.ModuleType("nf02909_sync")
    sync.plain_running, sync.deferred_running = threading.Event(), threading.Event()
    sync.limit = limit
    defer("nf02909_leaf")
    deferred = defer("nf02909_deferred")

    def importer():
        import nf02909_plain
        return nf02909_plain.VALUE

    def toucher():
        return deferred.LATE

results, errors = {}, {}


def run(job):
    try:
        results[job.__name__] = job()
    except BaseException as exc:
        errors[job.__name__] = f"{type(exc).__name__}:{exc}"


threads = [
    threading.Thread(target=run, args=(job,), name=job.__name__, daemon=True)
    for job in (importer, toucher)
]
for thread in threads:
    thread.start()
for thread in threads:
    thread.join(limit)
print(json.dumps({
    "hung": [thread.name for thread in threads if thread.is_alive()],
    "errors": errors,
    "results": results,
}), flush=True)
os._exit(0)  # a hung daemon thread must not block the child's exit
'''

_DEFERRED = """
import nf02909_sync as sync
EARLY = "early"
sync.deferred_running.set()
assert sync.plain_running.wait(sync.limit)
import nf02909_plain
LATE = "late"
"""

_PLAIN = """
import nf02909_sync as sync
sync.plain_running.set()
assert sync.deferred_running.wait(sync.limit)
import {module}
VALUE = {module}.{attribute}
"""


def _run(tmp_path: Path, scenario: str, limit: int) -> dict:
    completed = subprocess.run(
        [sys.executable, "-c", _CHILD, str(_SRC), str(tmp_path), scenario, str(limit)],
        cwd=str(_REPO),
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=600,
        check=False,
    )
    assert completed.returncode == 0, completed.stderr[-4000:]
    return json.loads(completed.stdout.strip().splitlines()[-1])


@pytest.mark.parametrize(
    ("module", "attribute", "value"),
    [
        # The importer needs an unrelated deferred module: nothing to wait for.
        ("nf02909_leaf", "VALUE", "leaf"),
        # A true cycle: one side must see the other partially initialised, as in
        # a single-threaded circular import, instead of waiting forever.
        ("nf02909_deferred", "EARLY", "early"),
    ],
)
def test_import_and_deferred_execution_do_not_deadlock(
    tmp_path: Path, module: str, attribute: str, value: str
) -> None:
    (tmp_path / "nf02909_leaf.py").write_text('VALUE = "leaf"\n', encoding="utf-8")
    (tmp_path / "nf02909_deferred.py").write_text(_DEFERRED, encoding="utf-8")
    (tmp_path / "nf02909_plain.py").write_text(
        _PLAIN.format(module=module, attribute=attribute), encoding="utf-8"
    )
    report = _run(tmp_path, "synthetic", 30)
    assert report == {
        "hung": [], "errors": {}, "results": {"importer": value, "toucher": "late"},
    }


def test_reconciler_import_and_process_launcher_use_do_not_deadlock(tmp_path: Path) -> None:
    report = _run(tmp_path, "product", 240)
    assert report == {
        "hung": [], "errors": {}, "results": {"importer": True, "toucher": True},
    }
