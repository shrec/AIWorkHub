"""Start the AIWorkHub Exchange server by itself when the user signs in to Windows.

    python exchange_server/autostart.py <install|remove|start|stop|status|run>

Standard library only, no administrator rights. ``install`` writes one value,
``AIWorkHubExchange``, under HKEY_CURRENT_USER\\...\\Run; the registry starts ``run``
with pythonw (no console), and ``run`` keeps the server up. The only other place
this script writes to is the data directory (log, lock, pid file).

The access token is never printed, logged or put on a command line: only the path
of the token file travels in the registered command.
"""

from __future__ import annotations

import argparse
import contextlib
import errno
import functools
import importlib.util
import json
import os
import signal
import socket
import subprocess
import sys
import time
import traceback
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

try:  # Windows only
    import winreg

    HAVE_WINREG = True
except ImportError:  # pragma: no cover - exercised through the HAVE_WINREG flag
    winreg = None  # type: ignore[assignment]
    HAVE_WINREG = False

try:  # Windows only
    import msvcrt
except ImportError:
    msvcrt = None  # type: ignore[assignment]

try:  # POSIX only
    import fcntl
except ImportError:
    fcntl = None  # type: ignore[assignment]

RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
VALUE_NAME = "AIWorkHubExchange"
COMMANDS = ("install", "remove", "start", "stop", "status", "run")

LOG_NAME = "server.log"
LOCK_NAME = "autostart.lock"
INFO_NAME = "autostart.json"
LOG_MAX_BYTES = 1024 * 1024
LOG_KEEP_BYTES = 256 * 1024

RETRY_FIRST_SECONDS = 5.0
RETRY_MAX_SECONDS = 60.0
RETRY_RESET_UPTIME_SECONDS = 600.0

PORT_WAIT_SECONDS = 15.0
STOP_WAIT_SECONDS = 10.0
LOCK_ATTEMPTS = 5
LOCK_ATTEMPT_PAUSE_SECONDS = 0.05

EXIT_OK = 0
EXIT_FAILED = 1
EXIT_REFUSED = 2
EXIT_NOT_RUNNING = 3

WINDOWS_ONLY_MESSAGE = (
    "autostart: starting the server at sign-in is available on Windows only."
)
WILDCARD_HOSTS = ("", "0.0.0.0", "::")


class AutostartError(Exception):
    """A named, expected failure; main prints the message and exits 1."""


@dataclass(frozen=True)
class Settings:
    host: str
    port: int
    data: Path
    token_file: Path


# --------------------------------------------------------------------------- the server module


@functools.cache
def server_module() -> Any:
    """The Exchange server module beside this file (its constants and load_token are the owner)."""
    loaded = sys.modules.get("aiworkhub_exchange")
    if loaded is not None:
        return loaded
    path = Path(__file__).resolve().parent / "aiworkhub_exchange.py"
    spec = importlib.util.spec_from_file_location("aiworkhub_exchange", path)
    if spec is None or spec.loader is None:
        raise AutostartError(f"cannot load the server file {path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules["aiworkhub_exchange"] = module
    try:
        spec.loader.exec_module(module)
    except BaseException:
        sys.modules.pop("aiworkhub_exchange", None)
        raise
    return module


# --------------------------------------------------------------------------- the two side effects


def registry_access(action: str, command: str | None = None) -> str | None:
    """The only registry access: 'get' returns the Run value or None; 'set'; 'delete'."""
    if winreg is None:
        raise AutostartError(WINDOWS_ONLY_MESSAGE)
    if action == "get":
        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY, 0, winreg.KEY_READ) as key:
                value, _kind = winreg.QueryValueEx(key, VALUE_NAME)
        except FileNotFoundError:
            return None
        return value if isinstance(value, str) and value else None
    if action == "set":
        if not command:
            raise AutostartError("no command line to register")
        with winreg.CreateKeyEx(
            winreg.HKEY_CURRENT_USER, RUN_KEY, 0, winreg.KEY_SET_VALUE
        ) as key:
            winreg.SetValueEx(key, VALUE_NAME, 0, winreg.REG_SZ, command)
        return None
    if action == "delete":
        try:
            with winreg.OpenKey(
                winreg.HKEY_CURRENT_USER, RUN_KEY, 0, winreg.KEY_SET_VALUE
            ) as key:
                winreg.DeleteValue(key, VALUE_NAME)
        except FileNotFoundError:
            pass  # a missing value is success
        return None
    raise AutostartError(f"unknown registry action {action!r}")


def spawn_detached(command: str) -> int:
    """The only process start: a detached, windowless child that outlives this process."""
    if os.name == "nt":
        argv: Any = command
        extra: dict[str, Any] = {
            "creationflags": subprocess.DETACHED_PROCESS
            | subprocess.CREATE_NEW_PROCESS_GROUP
            | subprocess.CREATE_NO_WINDOW
        }
    else:
        import shlex

        argv = shlex.split(command)
        extra = {"start_new_session": True}
    # Detached on purpose: the server must survive this short-lived command.
    process = subprocess.Popen(  # noqa: S603
        argv,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        close_fds=True,
        **extra,
    )
    return process.pid


# --------------------------------------------------------------------------- command line


def split_command_line(text: str) -> list[str]:
    """Inverse of subprocess.list2cmdline (the Windows argument rules)."""
    args: list[str] = []
    current: list[str] = []
    in_quotes = False
    has_token = False
    i = 0
    n = len(text)
    while i < n:
        char = text[i]
        if char == "\\":
            j = i
            while j < n and text[j] == "\\":
                j += 1
            count = j - i
            has_token = True
            if j < n and text[j] == '"':
                current.append("\\" * (count // 2))
                if count % 2:
                    current.append('"')
                    j += 1
            else:
                current.append("\\" * count)
            i = j
            continue
        if char == '"':
            in_quotes = not in_quotes
            has_token = True
        elif char in " \t" and not in_quotes:
            if has_token:
                args.append("".join(current))
                current = []
                has_token = False
        else:
            current.append(char)
            has_token = True
        i += 1
    if has_token:
        args.append("".join(current))
    return args


def interpreter() -> Path:
    """pythonw.exe beside sys.executable, else sys.executable."""
    executable = Path(sys.executable)
    windowless = executable.with_name("pythonw.exe")
    return windowless if windowless.is_file() else executable


def _port_value(value: str) -> int:
    return int(server_module()._port(value))


def build_parser() -> argparse.ArgumentParser:
    server = server_module()
    parser = argparse.ArgumentParser(
        prog="autostart.py",
        description="Start the AIWorkHub Exchange server when you sign in to Windows.",
    )
    sub = parser.add_subparsers(dest="command", required=True, metavar="|".join(COMMANDS))

    def options(p: argparse.ArgumentParser) -> None:
        p.add_argument("--host", default=server.DEFAULT_HOST, help="bind address")
        p.add_argument("--port", type=_port_value, default=server.DEFAULT_PORT, help="TCP port")
        p.add_argument("--data", type=Path, default=server.DEFAULT_DATA_DIR, help="data directory")
        p.add_argument(
            "--token-file", type=Path, default=None, help="token file (default: <data>/token)"
        )

    options(sub.add_parser("install", help="register the sign-in start and start the server now"))
    options(sub.add_parser("run", help="what the registry starts: keep the server up"))
    sub.add_parser("remove", help="stop the server and delete the registry value")
    sub.add_parser("start", help="start the registered server now")
    for name, text in (("stop", "stop the running server"), ("status", "show the state")):
        p = sub.add_parser(name, help=text)
        p.add_argument("--data", type=Path, default=None, help="data directory to inspect")
    return parser


def resolve_settings(namespace: argparse.Namespace) -> Settings:
    data = Path(namespace.data).resolve()
    token_file = namespace.token_file
    token = Path(token_file).resolve() if token_file is not None else data / "token"
    return Settings(str(namespace.host), int(namespace.port), data, token)


def build_command(settings: Settings) -> str:
    """The quoted command line the registry holds; it carries the token file path only."""
    return subprocess.list2cmdline(
        [
            str(interpreter()),
            str(Path(__file__).resolve()),
            "run",
            "--host",
            settings.host,
            "--port",
            str(settings.port),
            "--data",
            str(settings.data),
            "--token-file",
            str(settings.token_file),
        ]
    )


def settings_from_command(command: str) -> Settings:
    tokens = split_command_line(command)
    if len(tokens) < 3 or tokens[2] != "run":
        raise AutostartError(f"the registered command line is not understood: {command}")
    try:
        with contextlib.redirect_stderr(None):
            namespace = build_parser().parse_args(tokens[2:])
    except SystemExit:
        raise AutostartError(f"the registered command line is not understood: {command}") from None
    return resolve_settings(namespace)


def default_settings() -> Settings:
    server = server_module()
    data = Path(server.DEFAULT_DATA_DIR).resolve()
    return Settings(server.DEFAULT_HOST, server.DEFAULT_PORT, data, data / "token")


def registered_command() -> str | None:
    return registry_access("get") if HAVE_WINREG else None


# --------------------------------------------------------------------------- lock and pid file


def _is_contention(exc: OSError) -> bool:
    return exc.errno in (errno.EACCES, errno.EAGAIN, errno.EDEADLK)


def _try_lock(fd: int) -> bool:
    try:
        if msvcrt is not None:
            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
        elif fcntl is not None:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        else:
            raise AutostartError("no file locking is available on this system")
    except OSError as exc:
        if _is_contention(exc):
            return False
        raise
    return True


@contextlib.contextmanager
def instance_lock(data_dir: Path, *, attempts: int = 1, create: bool = True) -> Iterator[bool]:
    """Yield True while this process holds the exclusive lock, False when another does.

    The lock belongs to the open file descriptor: closing it, or the process ending
    in any way, releases it, so a crash never leaves it taken.
    """
    path = Path(data_dir) / LOCK_NAME
    if create:
        path.parent.mkdir(parents=True, exist_ok=True)
    elif not path.is_file():
        yield False  # no lock file: nobody ever held it, so the caller sees "free"
        return
    fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
    held = False
    try:
        for attempt in range(max(1, attempts)):
            held = _try_lock(fd)
            if held or attempt + 1 >= attempts:
                break
            time.sleep(LOCK_ATTEMPT_PAUSE_SECONDS)
        yield held
    finally:
        os.close(fd)


def lock_is_held(data_dir: Path) -> bool:
    """True while another process holds the instance lock (probed without keeping it)."""
    path = Path(data_dir) / LOCK_NAME
    if not path.is_file():
        return False
    with instance_lock(data_dir, create=False) as got:
        return not got


def read_info(data_dir: Path) -> dict[str, Any]:
    try:
        raw = json.loads((Path(data_dir) / INFO_NAME).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return raw if isinstance(raw, dict) else {}


def info_pid(info: dict[str, Any]) -> int | None:
    pid = info.get("pid")
    return pid if isinstance(pid, int) and not isinstance(pid, bool) and pid > 0 else None


def write_info(settings: Settings) -> None:
    info = {
        "pid": os.getpid(),
        "host": settings.host,
        "port": settings.port,
        "log": str(settings.data / LOG_NAME),
    }
    path = settings.data / INFO_NAME
    temp = path.with_name(INFO_NAME + ".tmp")
    temp.write_text(json.dumps(info), encoding="utf-8")
    os.replace(temp, path)


# --------------------------------------------------------------------------- log and supervisor


def trim_log(path: Path) -> None:
    """Keep only the last LOG_KEEP_BYTES of a log that starts above LOG_MAX_BYTES."""
    try:
        size = path.stat().st_size
    except FileNotFoundError:
        return
    if size <= LOG_MAX_BYTES:
        return
    with path.open("rb") as handle:
        handle.seek(size - LOG_KEEP_BYTES)
        tail = handle.read()
    newline = tail.find(b"\n")
    if newline >= 0:
        tail = tail[newline + 1 :]
    temp = path.with_name(path.name + ".tmp")
    temp.write_bytes(tail)
    os.replace(temp, path)


def log_line(message: str) -> None:
    stamp = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    print(f"{stamp} autostart: {message}", file=sys.stderr, flush=True)


def supervise(
    call: Callable[[], Any],
    *,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
    keep_going: Callable[[], bool] = lambda: True,
) -> None:
    """Call the server again after it returns or raises: 5 s, doubling to 60 s.

    The wait starts over once an attempt stayed up for 10 minutes. keep_going is
    only false in tests; in production the loop ends with the process.
    """
    delay = RETRY_FIRST_SECONDS
    while True:
        started = clock()
        try:
            result = call()
            reason = f"the server returned {result!r}"
        except Exception as exc:
            reason = f"the server failed: {type(exc).__name__}: {exc}\n{traceback.format_exc()}"
        except SystemExit as exc:
            reason = f"the server exited with {exc.code!r}"
        if clock() - started >= RETRY_RESET_UPTIME_SECONDS:
            delay = RETRY_FIRST_SECONDS
        if not keep_going():
            log_line(f"{reason}; not restarting")
            return
        log_line(f"{reason}; trying again in {delay:g} s")
        sleep(delay)
        delay = min(delay * 2, RETRY_MAX_SECONDS)


def run_instance(
    settings: Settings,
    *,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
    keep_going: Callable[[], bool] = lambda: True,
) -> int:
    """`run`: one instance only, all output in <data>/server.log, the server kept up."""
    with instance_lock(settings.data, attempts=LOCK_ATTEMPTS) as held:
        if not held:
            return EXIT_OK  # another instance serves; exit at once
        log_path = settings.data / LOG_NAME
        trim_log(log_path)
        argv = [
            "--host",
            settings.host,
            "--port",
            str(settings.port),
            "--data",
            str(settings.data),
            "--token-file",
            str(settings.token_file),
            "--quiet",
        ]
        # pythonw has no console: sys.stdout and sys.stderr are None, so both go to the log.
        with log_path.open("a", encoding="utf-8", errors="replace", buffering=1) as log:
            with contextlib.redirect_stdout(log), contextlib.redirect_stderr(log):
                try:
                    write_info(settings)
                    log_line(f"starting the server on {settings.host}:{settings.port}")
                    supervise(
                        lambda: server_module().main(argv),
                        sleep=sleep,
                        clock=clock,
                        keep_going=keep_going,
                    )
                finally:
                    with contextlib.suppress(OSError):
                        (settings.data / INFO_NAME).unlink()
    return EXIT_OK


# --------------------------------------------------------------------------- start, stop, status


def connect_host(host: str) -> str:
    return "127.0.0.1" if host in WILDCARD_HOSTS else host


def port_answers(host: str, port: int) -> bool:
    if port <= 0:
        return False
    try:
        with socket.create_connection((connect_host(host), port), timeout=1.0):
            return True
    except OSError:
        return False


def wait_for_port(
    host: str,
    port: int,
    timeout: float,
    *,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
) -> bool:
    deadline = clock() + timeout
    while True:
        if port_answers(host, port):
            return True
        if clock() >= deadline:
            return False
        sleep(0.25)


def stop_instance(
    data_dir: Path,
    *,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
) -> tuple[bool, str]:
    """End the running instance; the pid in autostart.json is trusted only while locked."""
    if not lock_is_held(data_dir):
        return True, "the server is not running"
    pid = info_pid(read_info(data_dir))
    if pid is None:
        return False, f"an instance holds the lock but {INFO_NAME} names no pid; nothing was ended"
    if pid == os.getpid():
        return False, "refusing to end this process"
    try:
        os.kill(pid, signal.SIGTERM)
    except OSError as exc:
        if not lock_is_held(data_dir):
            return True, f"stopped the server (pid {pid})"
        return False, f"cannot end pid {pid}: {exc.strerror or exc}"
    deadline = clock() + STOP_WAIT_SECONDS
    while lock_is_held(data_dir):
        if clock() >= deadline:
            return False, f"pid {pid} is still running after {STOP_WAIT_SECONDS:g} s"
        sleep(0.1)
    return True, f"stopped the server (pid {pid})"


def start_and_wait(settings: Settings, command: str) -> int:
    log_path = settings.data / LOG_NAME
    spawn_detached(command)
    address = f"{connect_host(settings.host)}:{settings.port}"
    if settings.port == 0:
        print("autostart: started; port 0 was asked for, so the port is not checked.")
        return EXIT_OK
    if wait_for_port(settings.host, settings.port, PORT_WAIT_SECONDS):
        print(f"autostart: the server answers on {address}.")
        return EXIT_OK
    print(
        f"autostart: the server did not answer on {address} within {PORT_WAIT_SECONDS:g} s; "
        f"see the log {log_path}",
        file=sys.stderr,
    )
    return EXIT_FAILED


def _unsupported() -> int:
    print(WINDOWS_ONLY_MESSAGE, file=sys.stderr)
    return EXIT_REFUSED


def cmd_install(namespace: argparse.Namespace) -> int:
    if not HAVE_WINREG:
        return _unsupported()
    settings = resolve_settings(namespace)
    try:
        server_module().load_token(settings.token_file)
    except server_module().TokenError as exc:
        print(f"autostart: refusing to install: {exc}", file=sys.stderr)
        return EXIT_REFUSED
    data_dirs = [settings.data]
    old = registered_command()
    if old is not None:
        with contextlib.suppress(AutostartError):
            old_data = settings_from_command(old).data
            if old_data not in data_dirs:
                data_dirs.append(old_data)
    for data_dir in data_dirs:
        ok, message = stop_instance(data_dir)
        if not ok:
            print(f"autostart: {message}", file=sys.stderr)
            return EXIT_FAILED
    command = build_command(settings)
    registry_access("set", command)
    print(f"autostart: registered {VALUE_NAME} to start at sign-in.")
    return start_and_wait(settings, command)


def cmd_remove(_namespace: argparse.Namespace) -> int:
    if not HAVE_WINREG:
        return _unsupported()
    command = registered_command()
    settings = settings_from_command(command) if command else default_settings()
    ok, message = stop_instance(settings.data)
    print(f"autostart: {message}.")
    if not ok:
        return EXIT_FAILED
    registry_access("delete")
    print(f"autostart: removed {VALUE_NAME} from the sign-in start.")
    return EXIT_OK


def cmd_start(_namespace: argparse.Namespace) -> int:
    if not HAVE_WINREG:
        return _unsupported()
    command = registered_command()
    if command is None:
        print("autostart: nothing is registered; run install first.", file=sys.stderr)
        return EXIT_FAILED
    settings = settings_from_command(command)
    if lock_is_held(settings.data):
        print("autostart: the server is already running.")
        return EXIT_OK
    return start_and_wait(settings, command)


def cmd_stop(namespace: argparse.Namespace) -> int:
    data = _data_for(namespace)
    ok, message = stop_instance(data)
    print(f"autostart: {message}.", file=None if ok else sys.stderr)
    return EXIT_OK if ok else EXIT_FAILED


def _data_for(namespace: argparse.Namespace) -> Path:
    if namespace.data is not None:
        return Path(namespace.data).resolve()
    command = registered_command()
    return (settings_from_command(command) if command else default_settings()).data


def cmd_status(namespace: argparse.Namespace) -> int:
    command = registered_command()
    settings = settings_from_command(command) if command else default_settings()
    data = Path(namespace.data).resolve() if namespace.data is not None else settings.data
    running = lock_is_held(data)
    info = read_info(data) if running else {}
    host = str(info.get("host", settings.host))
    port = info.get("port", settings.port)
    port = port if isinstance(port, int) and not isinstance(port, bool) else settings.port
    pid = info_pid(info) if running else None
    state = "no"
    if running:
        state = f"yes (pid {pid})" if pid is not None else "yes (pid unknown)"
    print(f"registered: {'yes' if command else 'no'}")
    print(f"running: {state}")
    print(f"port answers: {'yes' if port_answers(host, port) else 'no'}")
    print(f"address: http://{connect_host(host)}:{port}/")
    print(f"log file: {data / LOG_NAME}")
    return EXIT_OK if running else EXIT_NOT_RUNNING


def cmd_run(namespace: argparse.Namespace) -> int:
    return run_instance(resolve_settings(namespace))


HANDLERS: dict[str, Callable[[argparse.Namespace], int]] = {
    "install": cmd_install,
    "remove": cmd_remove,
    "start": cmd_start,
    "stop": cmd_stop,
    "status": cmd_status,
    "run": cmd_run,
}


def main(argv: Sequence[str] | None = None) -> int:
    namespace = build_parser().parse_args(list(sys.argv[1:] if argv is None else argv))
    try:
        return HANDLERS[namespace.command](namespace)
    except (AutostartError, OSError) as exc:
        message = f"autostart: {namespace.command} failed: {exc}"
        if namespace.command == "run":
            log_line(message)  # pythonw: stderr may be None; the log is set up in run_instance
        print(message, file=sys.stderr)
        return EXIT_FAILED


if __name__ == "__main__":
    sys.exit(main())
