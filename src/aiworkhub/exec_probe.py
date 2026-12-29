"""Exec probe for validation scratch roots (NF-2026-03331).

``probe_exec_dir`` answers one question: does a program placed directly in a
directory run?  It returns ``""`` when it does, otherwise a short stable cause,
so a slow disk (``timeout:5s``) is never confused with a noexec mount.  The
module imports nothing from ``worker_workspace`` (which keeps its size limit).
"""

from __future__ import annotations

import os
import subprocess
import uuid
from pathlib import Path

# ``platform_io`` is imported inside ``probe_exec_dir``, not here: worker_workspace
# imports this module at load, and a top-level platform_io import would pull in
# ``_platform_process`` before worker_workspace's guarded loader can name a
# missing private sibling as ImportError.

# POSIX probe payload; Windows copies COMSPEC (a native executable) instead.
EXEC_PROBE_SCRIPT = b"#!/bin/sh\nexit 0\n"


def _code(exc: BaseException) -> str:
    """The real errno / winerror of *exc*, else its type name."""
    winerror = getattr(exc, "winerror", None)
    if winerror:
        return str(winerror)
    if isinstance(exc, OSError) and exc.errno is not None:
        return str(exc.errno)
    return type(exc).__name__


def probe_exec_dir(directory: Path, timeout: float) -> str:
    """Return ``""`` if a file placed in *directory* runs, else the cause.

    Causes: symlink, not_a_directory, no_comspec, payload_unreadable,
    create_failed:<code>, write_failed:<code>, spawn_failed:<code>,
    exit_code:<n>, timeout:<seconds>s.  Never raises; the probe file is always
    removed (a scanner still holding it is no failure of the probe).
    """
    if directory.is_symlink():
        return "symlink"
    if not directory.is_dir():
        return "not_a_directory"
    from .platform_io import is_windows

    windows = is_windows()
    suffix = ".exe" if windows else ""
    # Short name: the AppContainer union2 scratch already sits near MAX_PATH and
    # CreateProcess refuses a longer image path (WinError 206).  The directory
    # is freshly and exclusively created, so 8 hex chars suffice.
    probe_path = directory / f".xp{uuid.uuid4().hex[:8]}{suffix}"
    comspec = ""
    if windows:
        comspec = os.environ.get("COMSPEC", "").strip()
        if not comspec:
            return "no_comspec"
        try:
            probe_payload = Path(comspec).read_bytes()
        except OSError:
            return "payload_unreadable"
    else:
        probe_payload = EXEC_PROBE_SCRIPT
    try:
        # The executable bit is requested directly on the atomic O_CREAT --
        # never via a separate chmod(2)/fchmod(2) follow-up call. This keeps
        # the probe usable where chmod-family syscalls are denied (nested under
        # ``_apply_metadata_seccomp``) and closes the create-then-chmod TOCTOU
        # window.  ``O_BINARY`` is mandatory on Windows: without it ``os.write``
        # performs CRLF translation and corrupts the private COMSPEC copy.
        fd = os.open(
            probe_path,
            os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_BINARY", 0),
            0o700,
        )
    except OSError as exc:
        return f"create_failed:{_code(exc)}"
    try:
        try:
            os.write(fd, probe_payload)
        except OSError as exc:
            return f"write_failed:{_code(exc)}"
        finally:
            os.close(fd)
        if windows:
            # Execute a private copy from the candidate itself: invoking the
            # original COMSPEC would only prove cmd.exe can *read* the
            # directory, not that policy lets a native artifact there execute.
            argv = [str(probe_path), "/d", "/c", "exit 0"]
            probe_env = {
                "COMSPEC": comspec,
                "PATH": os.environ.get("PATH", ""),
                "SystemRoot": os.environ.get("SystemRoot", r"C:\Windows"),
            }
        else:
            argv = [str(probe_path)]
            probe_env = {"PATH": "/usr/bin:/bin"}
        try:
            result = subprocess.run(
                argv,
                cwd=str(directory),
                env=probe_env,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=timeout,
                check=False,
                shell=False,
            )
        except subprocess.TimeoutExpired:
            return f"timeout:{timeout:g}s"
        except OSError as exc:
            return f"spawn_failed:{_code(exc)}"
        return "" if result.returncode == 0 else f"exit_code:{result.returncode}"
    finally:
        try:
            probe_path.unlink(missing_ok=True)
        except OSError:
            pass  # a scanner may still hold the file; the caller removes the root


_causes: dict[str, str] = {}  # failed directory -> cause, taken by the one caller


def probe_with_retry(directory: Path) -> bool:
    """True when a file in *directory* runs within 5 s, or on one second try within 30 s.

    A slow disk is no noexec mount. On failure the second cause is kept for take_cause().
    """
    if not probe_exec_dir(directory, 5):
        return True
    cause = probe_exec_dir(directory, 30)
    if cause:
        _causes[str(directory)] = cause
    return not cause


def take_cause(directory: Path) -> str:
    """":<cause>" of the last failed probe of *directory* (removed on read), else ""."""
    cause = _causes.pop(str(directory), "")
    return f":{cause}" if cause else ""
