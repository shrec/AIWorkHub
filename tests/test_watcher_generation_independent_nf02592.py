"""NF-2026-02592: the published watcher command survives a runtime hot swap.

An installed server runs from ``<storage>/runtime/generations/<gen>/runtime``
and ``runtime/current.json`` names the current generation.  The command must not
name one generation's directory, and a running ``--follow`` watcher must continue
in the generation the pointer moves to without losing or repeating a callback.
"""

from __future__ import annotations

import importlib.util
import io
import json
import os
import shlex
import shutil
import subprocess
import sys
from pathlib import Path
from types import ModuleType

import pytest

from aiworkhub import manager_callback_watch as watch
from aiworkhub import runtime_generation as real_rg
from aiworkhub import tool_guard_hook as hook


def _install_generation(storage: Path, name: str, *, package: bool = True) -> Path:
    runtime = storage / "runtime" / "generations" / name / "runtime"
    (runtime / "aiworkhub").mkdir(parents=True)
    if package:
        (runtime / "aiworkhub" / "__init__.py").write_text("", encoding="utf-8")
    return runtime


def _point(storage: Path, name: str) -> None:
    (storage / "runtime" / "current.json").write_text(
        json.dumps({"schema_id": real_rg.CURRENT_SCHEMA_ID, "generation": name}), encoding="utf-8"
    )


def _load_installed_runtime_generation(runtime: Path) -> ModuleType:
    """The real module, loaded from a generation directory so its ``__file__`` is there."""

    target = runtime / "aiworkhub" / "runtime_generation.py"
    shutil.copyfile(real_rg.__file__, target)
    spec = importlib.util.spec_from_file_location("rg_installed_nf02592", target)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def installed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path, ModuleType]:
    storage = tmp_path / "storage"
    g1 = _install_generation(storage, "g1")
    module = _load_installed_runtime_generation(g1)
    _point(storage, "g1")
    monkeypatch.setitem(sys.modules, "aiworkhub.runtime_generation", module)
    return storage, g1, module


def test_source_checkout_keeps_the_generation_bound_command(tmp_path: Path) -> None:
    assert real_rg.ensure_stable_entry() is None
    assert real_rg.successor_runtime() is None
    argv, env = hook.watcher_launcher(tmp_path)
    assert argv[1:] == ["-m", "aiworkhub.manager_callback_watch"]
    assert "PYTHONPATH" in env


def test_installed_command_names_no_generation_directory(installed, tmp_path: Path) -> None:
    storage, g1, _module = installed
    command = hook.manager_watch_command(tmp_path, "sess-1")
    words = shlex.split(command)
    entry = (storage / "runtime" / "bin" / real_rg.STABLE_ENTRY_NAME).as_posix()
    assert words[0] == Path(sys.executable).as_posix()
    assert words[1:3] == [entry, "aiworkhub.manager_callback_watch"]
    assert "generations" not in command and "PYTHONPATH" not in command
    assert words[words.index("--origin-thread-id") + 1] == "sess-1"
    assert "--follow" in words
    argv, env = hook.watcher_launcher(tmp_path)
    assert env == {} and argv[1] == entry


def test_stable_entry_is_a_byte_copy_and_idempotent(installed) -> None:
    storage, g1, module = installed
    entry = module.ensure_stable_entry()
    assert entry == storage / "runtime" / "bin" / real_rg.STABLE_ENTRY_NAME
    assert entry.read_bytes() == (g1 / "aiworkhub" / "runtime_generation.py").read_bytes()
    stamp = entry.stat().st_mtime_ns
    assert module.ensure_stable_entry() == entry
    assert entry.stat().st_mtime_ns == stamp
    assert [p.name for p in entry.parent.iterdir()] == [real_rg.STABLE_ENTRY_NAME]


def _run_entry(entry: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-I", str(entry), *args], capture_output=True, text=True, timeout=60, check=False
    )


def test_entry_resolves_the_current_pointer_when_it_starts(installed) -> None:
    storage, g1, module = installed
    entry = module.ensure_stable_entry()
    for name in ("g2", "g3"):
        runtime = _install_generation(storage, name)
        (runtime / "aiworkhub" / "probe.py").write_text(
            f"import sys\nprint({name!r}, *sys.argv[1:])\n", encoding="utf-8"
        )
    _point(storage, "g2")
    assert _run_entry(entry, "aiworkhub.probe", "a", "b").stdout.split() == ["g2", "a", "b"]
    # A hot swap, then the old generation is collected: the same command follows.
    _point(storage, "g3")
    shutil.rmtree(storage / "runtime" / "generations" / "g1")
    shutil.rmtree(storage / "runtime" / "generations" / "g2")
    assert _run_entry(entry, "aiworkhub.probe", "c").stdout.split() == ["g3", "c"]


def test_entry_refuses_with_a_named_cause(installed) -> None:
    storage, _g1, module = installed
    entry = module.ensure_stable_entry()
    refused = _run_entry(entry, "os")
    assert refused.returncode == 2 and "runtime_entry_module_refused" in refused.stderr
    _point(storage, "g9")
    missing = _run_entry(entry, "aiworkhub.probe")
    assert missing.returncode == 2 and "runtime_generation_missing" in missing.stderr
    (storage / "runtime" / "current.json").unlink()
    nopointer = _run_entry(entry, "aiworkhub.probe")
    assert nopointer.returncode == 2 and "runtime_pointer_unreadable" in nopointer.stderr


def test_successor_runtime_only_for_a_present_different_generation(installed) -> None:
    storage, _g1, module = installed
    assert module.successor_runtime() is None
    g2 = _install_generation(storage, "g2")
    _point(storage, "g2")
    assert module.successor_runtime() == g2
    broken = _install_generation(storage, "g3", package=False)
    _point(storage, "g3")
    assert broken.exists() and module.successor_runtime() is None
    (storage / "runtime" / "current.json").write_text("{", encoding="utf-8")
    assert module.successor_runtime() is None


def _args(tmp_path: Path, *extra: str) -> list[str]:
    return [
        "--repo", str(tmp_path), "--provider", "claude", "--origin-thread-id", "t-1",
        "--poll-interval", "0.05", "--no-heartbeat", *extra,
    ]


def test_successor_gets_remaining_timeout_and_the_seen_digests(
    installed, capfd: pytest.CaptureFixture[str]
) -> None:
    storage, _g1, _module = installed
    g2 = _install_generation(storage, "g2")
    (g2 / "aiworkhub" / "manager_callback_watch.py").write_text(
        "import json, sys\n"
        "print(json.dumps({'argv': sys.argv[1:], 'seen': json.load(sys.stdin)}))\n"
        "raise SystemExit(7)\n",
        encoding="utf-8",
    )
    seen = {watch._identity_digest(f"batch_id:{n}"): None for n in range(1024)}
    namespace = watch.argparse.Namespace(
        repo="/r", provider="claude", origin_thread_id="t-1", poll_interval=0.05, no_heartbeat=False
    )
    assert watch._run_successor(namespace, g2, seen, 12.5) == 7
    report = json.loads(capfd.readouterr().out)
    argv = report["argv"]
    assert report["seen"] == list(seen)
    assert "--timeout=12.5" in argv and f"--parent-pid={os.getpid()}" in argv
    assert "--follow" in argv and "--seen-handoff" in argv and "--no-heartbeat" not in argv
    # Bounded: no digest travels on the command line, only on stdin.
    assert max(len(item) for item in argv) < 200


def test_follow_continues_in_the_new_generation_without_reannouncing(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    batch = {"batch_id": "b-1", "cards": []}
    successors = iter([None, tmp_path / "g2-runtime"])
    calls: list[dict] = []
    monkeypatch.setattr(watch.callback_store, "resolve_db_path", lambda repo: tmp_path / "db")
    monkeypatch.setattr(watch, "_peek_once", lambda *a, **k: batch)
    monkeypatch.setattr(watch.runtime_generation, "successor_runtime", lambda: next(successors))

    def fake_run(args, runtime, seen, remaining):
        calls.append({"runtime": runtime, "seen": list(seen), "remaining": remaining})
        return 3

    monkeypatch.setattr(watch, "_run_successor", fake_run)
    assert watch.main(_args(tmp_path, "--follow", "--timeout", "30")) == 3
    announced = [line for line in capsys.readouterr().out.splitlines() if "callback_pending" in line]
    assert len(announced) == 1
    assert calls[0]["runtime"] == tmp_path / "g2-runtime"
    assert calls[0]["seen"] == [watch._identity_digest("batch_id:b-1")]
    assert 0 < calls[0]["remaining"] <= 30


def test_a_successor_that_cannot_start_is_not_retried_every_poll(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    attempts: list[Path] = []
    monkeypatch.setattr(watch.callback_store, "resolve_db_path", lambda repo: tmp_path / "db")
    monkeypatch.setattr(watch, "_peek_once", lambda *a, **k: None)
    monkeypatch.setattr(watch.runtime_generation, "successor_runtime", lambda: tmp_path / "g2")
    monkeypatch.setattr(watch, "_run_successor", lambda args, runtime, *a: attempts.append(runtime))
    assert watch.main(_args(tmp_path, "--follow", "--timeout", "0.3")) == watch.EXIT_TIMEOUT
    assert attempts == [tmp_path / "g2"]


def test_one_shot_never_reexecs(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(watch.callback_store, "resolve_db_path", lambda repo: tmp_path / "db")
    monkeypatch.setattr(watch, "_peek_once", lambda *a, **k: None)

    def boom() -> Path:
        raise AssertionError("the one-shot form must not look for a successor")

    monkeypatch.setattr(watch.runtime_generation, "successor_runtime", boom)
    assert watch.main(_args(tmp_path, "--timeout", "0.1")) == watch.EXIT_TIMEOUT


def test_a_handed_off_batch_is_not_announced_again(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps([watch._identity_digest("batch_id:b-1")])))
    batches = iter([{"batch_id": "b-1"}] + [{"batch_id": "b-2"}] * 50)
    monkeypatch.setattr(watch.callback_store, "resolve_db_path", lambda repo: tmp_path / "db")
    monkeypatch.setattr(watch, "_peek_once", lambda *a, **k: next(batches))
    code = watch.main(_args(tmp_path, "--follow", "--timeout", "0.2", "--seen-handoff"))
    assert code == watch.EXIT_TIMEOUT
    lines = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert [line["batch_id"] for line in lines if line["status"] == "callback_pending"] == ["b-2"]


def test_unreadable_handoff_is_named_and_ignored(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    assert watch._load_seen_handoff(False) == []
    monkeypatch.setattr(sys, "stdin", io.StringIO(""))
    assert watch._load_seen_handoff(True) == []
    assert "seen_handoff_unreadable" in capsys.readouterr().err
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(["a", 1])))
    assert watch._load_seen_handoff(True) == []
    assert "seen_handoff_unreadable" in capsys.readouterr().err
    big = json.dumps([str(n) for n in range(watch.FOLLOW_SEEN_LIMIT + 10)])
    monkeypatch.setattr(sys, "stdin", io.StringIO(big))
    assert len(watch._load_seen_handoff(True)) == watch.FOLLOW_SEEN_LIMIT


def test_handoff_read_is_bounded(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    class Stream:
        asked: list[int] = []

        def read(self, size: int = -1) -> str:
            self.asked.append(size)
            return "[" + '"x",' * (size + 1)

    stream = Stream()
    monkeypatch.setattr(sys, "stdin", stream)
    assert watch._load_seen_handoff(True) == []
    assert stream.asked == [watch.FOLLOW_SEEN_LIMIT * 80]
    assert "seen_handoff_unreadable" in capsys.readouterr().err


def _dead_pid() -> int:
    finished = subprocess.Popen([sys.executable, "-c", "pass"])
    finished.wait()
    return finished.pid


def test_a_successor_whose_parent_is_dead_exits_without_announcing(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(watch.callback_store, "resolve_db_path", lambda repo: tmp_path / "db")
    monkeypatch.setattr(watch, "_peek_once", lambda *a, **k: {"batch_id": "b-1"})
    code = watch.main(_args(tmp_path, "--follow", "--timeout", "30", f"--parent-pid={_dead_pid()}"))
    assert code == watch.EXIT_PARENT_EXITED != 0
    out = capsys.readouterr().out
    assert "parent_exited" in out and "callback_pending" not in out


def test_a_live_parent_does_not_stop_the_watch(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(watch.callback_store, "resolve_db_path", lambda repo: tmp_path / "db")
    monkeypatch.setattr(watch, "_peek_once", lambda *a, **k: None)
    args = _args(tmp_path, "--follow", "--timeout", "0.2", f"--parent-pid={os.getpid()}")
    assert watch.main(args) == watch.EXIT_TIMEOUT


def test_a_waiting_watcher_stops_its_successor_when_its_own_parent_dies(
    installed, capfd: pytest.CaptureFixture[str]
) -> None:
    storage, _g1, _module = installed
    g2 = _install_generation(storage, "g2")
    (g2 / "aiworkhub" / "manager_callback_watch.py").write_text(
        "import sys, time\nsys.stdin.read()\ntime.sleep(60)\n", encoding="utf-8"
    )
    namespace = watch.argparse.Namespace(
        repo="/r", provider="claude", origin_thread_id="t-1", poll_interval=0.05,
        no_heartbeat=False, parent_pid=_dead_pid(),
    )
    assert watch._run_successor(namespace, g2, {}, 30.0) == watch.EXIT_PARENT_EXITED
    assert "parent_exited" in capfd.readouterr().out


def test_successor_argv_passes_every_value_as_one_word() -> None:
    namespace = watch.argparse.Namespace(
        repo="-repo", provider="-p", origin_thread_id="-t", poll_interval=0.5, no_heartbeat=False
    )
    argv = watch._successor_argv(namespace, 9.0)
    tail = argv[argv.index(watch.WATCHER_MODULE) + 1 :]
    assert tail == [
        "--repo=-repo", "--provider=-p", "--origin-thread-id=-t", "--timeout=9.0",
        "--poll-interval=0.5", f"--parent-pid={os.getpid()}", "--follow", "--seen-handoff",
    ]
    namespace.no_heartbeat = True
    assert watch._successor_argv(namespace, 1.0)[-1] == "--no-heartbeat"
