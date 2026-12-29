"""exchange_server/autostart.py: sign-in start of the Exchange server.

The registry and the detached process start are replaced in every test (an autouse
fixture), so nothing here touches the real Run key or leaves a process behind. The
lock and stop tests use real child processes on a temporary data directory.
"""

from __future__ import annotations

import contextlib
import importlib.util
import json
import os
import re
import signal
import socket
import subprocess
import sys
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPT = REPO_ROOT / "exchange_server" / "autostart.py"
SERVER_FILE = REPO_ROOT / "exchange_server" / "aiworkhub_exchange.py"
README = REPO_ROOT / "exchange_server" / "README.md"
TOKEN = "t0ken-" + "x" * 30


def _load(name: str, path: Path) -> Any:
    if name in sys.modules:
        return sys.modules[name]
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


server = _load("aiworkhub_exchange_under_test", SERVER_FILE)
autostart = _load("aiworkhub_autostart_under_test", SCRIPT)


class FakeSystem:
    """Stands in for the registry Run value and for the detached process start."""

    def __init__(self) -> None:
        self.value: str | None = None
        self.registry_calls: list[tuple[str, str | None]] = []
        self.spawned: list[str] = []

    def registry_access(self, action: str, command: str | None = None) -> str | None:
        self.registry_calls.append((action, command))
        if action == "get":
            return self.value
        if action == "set":
            self.value = command
        elif action == "delete":
            self.value = None
        return None

    def spawn_detached(self, command: str) -> int:
        self.spawned.append(command)
        return 4242


@pytest.fixture(autouse=True)
def fake_system(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> FakeSystem:
    system = FakeSystem()
    monkeypatch.setattr(autostart, "HAVE_WINREG", True)
    monkeypatch.setattr(autostart, "registry_access", system.registry_access)
    monkeypatch.setattr(autostart, "spawn_detached", system.spawn_detached)
    monkeypatch.setattr(autostart, "server_module", lambda: server)
    # The server's real default data directory must never be probed or stopped by a test.
    monkeypatch.setattr(server, "DEFAULT_DATA_DIR", tmp_path / "default-data")
    return system


@pytest.fixture
def data_dir(tmp_path: Path) -> Path:
    path = tmp_path / "data dir"
    path.mkdir()
    return path


@pytest.fixture
def token_file(data_dir: Path) -> Path:
    path = data_dir / "token"
    path.write_text(TOKEN, encoding="ascii")
    return path


def _free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])


# --------------------------------------------------------------------------- install


def test_install_writes_one_quoted_value_without_the_token(
    fake_system: FakeSystem, data_dir: Path, token_file: Path
) -> None:
    code = autostart.main(
        ["install", "--port", "0", "--data", str(data_dir), "--token-file", str(token_file)]
    )
    assert code == 0
    assert [call[0] for call in fake_system.registry_calls if call[0] != "get"] == ["set"]
    command = fake_system.value
    assert command is not None and TOKEN not in command
    assert f'"{data_dir.resolve()}"' in command  # the path has a space, so it is quoted
    tokens = autostart.split_command_line(command)
    assert Path(tokens[0]).is_absolute() and Path(tokens[0]).name.lower().startswith("python")
    assert Path(tokens[1]) == SCRIPT.resolve()
    assert tokens[2] == "run"
    assert tokens[tokens.index("--data") + 1] == str(data_dir.resolve())
    assert tokens[tokens.index("--token-file") + 1] == str(token_file.resolve())
    assert tokens[tokens.index("--host") + 1] == server.DEFAULT_HOST
    assert fake_system.spawned == [command]


def test_install_defaults_come_from_the_server(fake_system: FakeSystem, data_dir: Path) -> None:
    settings = autostart.resolve_settings(autostart.build_parser().parse_args(["install"]))
    assert settings.host == server.DEFAULT_HOST
    assert settings.port == server.DEFAULT_PORT
    assert settings.data == Path(server.DEFAULT_DATA_DIR).resolve()
    assert settings.token_file == settings.data / "token"


@pytest.mark.parametrize("content", [None, "short", "has space in it but is long enough!!"])
def test_install_refuses_a_bad_token_file(
    fake_system: FakeSystem,
    data_dir: Path,
    token_file: Path,
    content: str | None,
    capsys: pytest.CaptureFixture[str],
) -> None:
    if content is None:
        token_file.unlink()
    else:
        token_file.write_text(content, encoding="ascii")
    code = autostart.main(["install", "--port", "0", "--data", str(data_dir)])
    assert code == 2
    assert fake_system.registry_calls == []
    assert fake_system.spawned == []
    assert "refusing to install" in capsys.readouterr().err


def test_second_install_replaces_the_first(
    fake_system: FakeSystem, data_dir: Path, token_file: Path
) -> None:
    base = ["--data", str(data_dir), "--token-file", str(token_file)]
    assert autostart.main(["install", "--port", "0", *base]) == 0
    first = fake_system.value
    assert autostart.main(["install", "--port", "0", "--host", "0.0.0.0", *base]) == 0
    second = fake_system.value
    assert first != second and second is not None and "0.0.0.0" in second
    assert [c for c in fake_system.registry_calls if c[0] == "set"] == [
        ("set", first),
        ("set", second),
    ]
    assert fake_system.spawned == [first, second]


def test_remove_and_start_without_a_value(
    fake_system: FakeSystem, data_dir: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert autostart.main(["start"]) == 1
    assert "nothing is registered" in capsys.readouterr().err
    assert fake_system.spawned == []
    assert autostart.main(["remove"]) == 0  # a missing value is success
    assert fake_system.value is None


def test_start_spawns_the_registered_command_and_remove_deletes_it(
    fake_system: FakeSystem, data_dir: Path, token_file: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    base = ["--data", str(data_dir), "--token-file", str(token_file), "--port", "0"]
    assert autostart.main(["install", *base]) == 0
    fake_system.spawned.clear()
    assert autostart.main(["start"]) == 0
    assert fake_system.spawned == [fake_system.value]
    assert autostart.main(["remove"]) == 0
    assert fake_system.value is None


def test_no_winreg_means_one_sentence_and_exit_2(
    fake_system: FakeSystem, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(autostart, "HAVE_WINREG", False)
    for command in ("install", "remove", "start"):
        assert autostart.main([command]) == 2
        err = capsys.readouterr().err.strip()
        assert "Windows only" in err and "\n" not in err
    assert fake_system.registry_calls == [] and fake_system.spawned == []


def test_split_command_line_inverts_list2cmdline() -> None:
    parts = ["C:\\Program Files\\Py\\pythonw.exe", "a b\\", 'q"uote', "plain", "", "x\\\\y z"]
    assert autostart.split_command_line(subprocess.list2cmdline(parts)) == parts


# --------------------------------------------------------------------------- run: keep it up


class _FlakyServer:
    """main() fails twice (raise, then nonzero return), then serves and asks to stop."""

    def __init__(self, stop: list[bool]) -> None:
        self.calls: list[list[str]] = []
        self.stop = stop

    def main(self, argv: list[str]) -> int:
        self.calls.append(list(argv))
        if len(self.calls) == 1:
            raise RuntimeError("boom one")
        if len(self.calls) == 2:
            return 2
        print("serving now", file=sys.stderr)
        self.stop.append(True)
        return 0


def _run_settings(data_dir: Path, token_file: Path) -> Any:
    namespace = autostart.build_parser().parse_args(
        ["run", "--port", "0", "--data", str(data_dir), "--token-file", str(token_file)]
    )
    return autostart.resolve_settings(namespace)


def test_run_retries_with_injected_waits_and_logs_the_reasons(
    monkeypatch: pytest.MonkeyPatch, data_dir: Path, token_file: Path
) -> None:
    stop: list[bool] = []
    flaky = _FlakyServer(stop)
    monkeypatch.setattr(server, "main", flaky.main)
    waits: list[float] = []
    code = autostart.run_instance(
        _run_settings(data_dir, token_file),
        sleep=waits.append,
        clock=lambda: 0.0,
        keep_going=lambda: not stop,
    )
    assert code == 0
    assert waits == [5.0, 10.0]
    assert len(flaky.calls) == 3
    assert "--quiet" in flaky.calls[0]
    log = (data_dir / "server.log").read_text(encoding="utf-8")
    assert "boom one" in log and "returned 2" in log and "serving now" in log
    assert "trying again in 5 s" in log and "trying again in 10 s" in log
    assert TOKEN not in log
    assert not (data_dir / "autostart.json").exists()  # cleaned up after the run


def test_retry_wait_doubles_to_a_cap_and_resets_after_long_uptime() -> None:
    waits: list[float] = []
    uptimes = iter([1] * 6 + [700] + [1])  # attempt durations: 7 attempts, then one more
    state = {"now": 0.0, "n": 0}

    def clock() -> float:
        return state["now"]

    def call() -> int:
        state["n"] += 1
        state["now"] += next(uptimes)
        raise RuntimeError("down")

    autostart.supervise(
        call,
        sleep=waits.append,
        clock=clock,
        keep_going=lambda: state["n"] < 8,
    )
    assert waits == [5.0, 10.0, 20.0, 40.0, 60.0, 60.0, 5.0]


def test_run_trims_a_log_that_starts_above_the_limit(
    monkeypatch: pytest.MonkeyPatch, data_dir: Path, token_file: Path
) -> None:
    log_path = data_dir / "server.log"
    line = b"old line of the log\n"
    log_path.write_bytes(line * ((autostart.LOG_MAX_BYTES // len(line)) + 10))
    assert log_path.stat().st_size > autostart.LOG_MAX_BYTES
    stop: list[bool] = []

    def once(argv: list[str]) -> int:
        stop.append(True)
        return 0

    monkeypatch.setattr(server, "main", once)
    autostart.run_instance(
        _run_settings(data_dir, token_file),
        sleep=lambda _s: None,
        keep_going=lambda: not stop,
    )
    size = log_path.stat().st_size
    assert size <= autostart.LOG_KEEP_BYTES + 1024
    text = log_path.read_text(encoding="utf-8")
    assert text.startswith("old line of the log\n")  # cut on a line boundary
    assert "starting the server" in text


def test_a_small_log_is_appended_not_trimmed(
    monkeypatch: pytest.MonkeyPatch, data_dir: Path, token_file: Path
) -> None:
    (data_dir / "server.log").write_text("earlier\n", encoding="utf-8")
    stop: list[bool] = []

    def once(argv: list[str]) -> int:
        stop.append(True)
        return 0

    monkeypatch.setattr(server, "main", once)
    autostart.run_instance(
        _run_settings(data_dir, token_file), sleep=lambda _s: None, keep_going=lambda: not stop
    )
    assert (data_dir / "server.log").read_text(encoding="utf-8").startswith("earlier\n")


def test_a_missing_token_is_retried_not_fatal(
    monkeypatch: pytest.MonkeyPatch, data_dir: Path, token_file: Path
) -> None:
    token_file.unlink()
    calls: list[int] = []
    stop: list[bool] = []
    original_main = server.main

    def real_main(argv: list[str]) -> int:
        calls.append(1)
        code = int(original_main(argv))
        if len(calls) >= 2:
            stop.append(True)
        return code

    monkeypatch.setattr(server, "main", real_main)
    waits: list[float] = []
    autostart.run_instance(
        _run_settings(data_dir, token_file),
        sleep=waits.append,
        keep_going=lambda: not stop,
    )
    assert waits == [5.0]
    assert "refusing to start" in (data_dir / "server.log").read_text(encoding="utf-8")


# --------------------------------------------------------------------------- real processes


def _child_command(data_dir: Path, token_file: Path, port: int) -> list[str]:
    return [
        # The base interpreter: a venv launcher would add a second process in between.
        getattr(sys, "_base_executable", sys.executable),
        str(SCRIPT),
        "run",
        "--port",
        str(port),
        "--data",
        str(data_dir),
        "--token-file",
        str(token_file),
    ]


@contextlib.contextmanager
def _running_child(
    data_dir: Path, token_file: Path, port: int
) -> Iterator[subprocess.Popen[bytes]]:
    process = subprocess.Popen(
        _child_command(data_dir, token_file, port),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        yield process
    finally:
        if process.poll() is None:
            process.kill()
        process.wait(timeout=30)
        # Whatever the interpreter launcher did, no holder may outlive the test.
        leftover = autostart.info_pid(autostart.read_info(data_dir))
        if leftover is not None and autostart.lock_is_held(data_dir):
            with contextlib.suppress(OSError):
                os.kill(leftover, signal.SIGTERM)


def _wait_until(predicate: Any, seconds: float = 30.0) -> bool:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.1)
    return False


def _answers(port: int) -> bool:
    return bool(autostart.port_answers("127.0.0.1", port))


def test_second_run_exits_0_and_a_killed_holder_frees_the_lock(
    data_dir: Path, token_file: Path
) -> None:
    port = _free_port()
    with _running_child(data_dir, token_file, port) as first:
        assert _wait_until(lambda: _answers(port)), "first instance never served"
        assert autostart.lock_is_held(data_dir)
        assert autostart.info_pid(autostart.read_info(data_dir)) == first.pid
        second = subprocess.run(
            _child_command(data_dir, token_file, _free_port()),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=60,
            check=False,
        )
        assert second.returncode == 0
        assert first.poll() is None  # the first one is untouched
        first.kill()
        first.wait(timeout=30)
    assert _wait_until(lambda: not autostart.lock_is_held(data_dir), 10.0)
    port_again = _free_port()
    with _running_child(data_dir, token_file, port_again) as third:
        assert _wait_until(lambda: _answers(port_again)), "restart after the kill never served"
        assert autostart.lock_is_held(data_dir)
        assert third.poll() is None
    log = (data_dir / "server.log").read_text(encoding="utf-8", errors="replace")
    assert TOKEN not in log


def test_stop_ends_the_holder_and_status_reports_both_states(
    data_dir: Path, token_file: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    port = _free_port()
    assert autostart.main(["status", "--data", str(data_dir)]) == 3
    assert "running: no" in capsys.readouterr().out
    with _running_child(data_dir, token_file, port) as child:
        assert _wait_until(lambda: _answers(port) and autostart.lock_is_held(data_dir))
        assert autostart.main(["status", "--data", str(data_dir)]) == 0
        out = capsys.readouterr().out
        assert "running: yes" in out and f"pid {child.pid}" in out
        assert "port answers: yes" in out
        assert f"http://127.0.0.1:{port}/" in out
        assert str(data_dir.resolve() / "server.log") in out
        assert TOKEN not in out
        assert autostart.main(["stop", "--data", str(data_dir)]) == 0
        assert child.wait(timeout=30) is not None
    assert not autostart.lock_is_held(data_dir)
    assert autostart.main(["stop", "--data", str(data_dir)]) == 0  # none running is success
    assert TOKEN not in capsys.readouterr().out


def test_stop_and_status_ignore_a_stale_pid_file(
    data_dir: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    (data_dir / "autostart.json").write_text(
        json.dumps({"pid": os.getpid(), "host": "127.0.0.1", "port": 1}), encoding="utf-8"
    )
    killed: list[int] = []
    monkeypatch.setattr(autostart.os, "kill", lambda pid, sig: killed.append(pid))
    assert autostart.main(["stop", "--data", str(data_dir)]) == 0
    assert autostart.main(["status", "--data", str(data_dir)]) == 3
    out = capsys.readouterr().out
    assert "running: no" in out and str(os.getpid()) not in out
    assert killed == []


# --------------------------------------------------------------------------- README


def test_readme_commands_match_the_parser() -> None:
    text = README.read_text(encoding="utf-8")
    start = text.index("## Start at sign-in (Windows)")
    section = text[start : text.index("\n## ", start + 1)]
    assert "HKEY_CURRENT_USER" in section
    lines = re.findall(r"^python exchange_server/autostart\.py (.+)$", section, re.MULTILINE)
    commands = {line.split()[0] for line in lines}
    assert {"install", "status", "stop", "start", "remove"} <= commands
    assert any("--host 0.0.0.0" in line for line in lines)
    parser = autostart.build_parser()
    for line in lines:
        namespace = parser.parse_args(line.split())
        assert namespace.command == line.split()[0]
    for word in ("server.log", "Firewall", "stop", "start"):
        assert word in section
    assert text.index("## Run it") < start < text.index("## LAN access")
