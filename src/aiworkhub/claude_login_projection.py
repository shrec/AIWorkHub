"""Worker projection of the host Claude login (NF-2026-03205).

A Claude worker used to receive a byte copy of ``~/.claude/.credentials.json``,
refresh token included.  Whichever process renewed the login first made every
other copy stale, so all running workers ended together with a provider 401
(measured 2026-12-26: several repositories at once, 6.70 USD lost in one
worker).  The worker copy now holds only the ``claudeAiOauth`` object without
its ``refreshToken``: a worker can no longer renew -- and so can no longer
invalidate -- the host login, and no other top-level key (MCP logins) reaches
the worker home.  A file that is not JSON of that shape keeps the byte copy.

Measured with fake logins (Claude CLI 2.1.352): a running CLI whose copy has
no refresh token re-reads the file after a 401 and continues the same session
if the file was replaced within about 1 s.  :class:`LiveLoginUpdater` lets the
supervisor re-project a changed host login while the child runs, and
``claude_auth.renew_host_login_if_due`` renews a host login about to expire.

The replaced copy stays readable for the sandboxed worker because it is
written as a temporary file inside the worker's own ``.claude`` directory and
renamed over the old copy there:

* AppContainer: the worker home carries an inheritable (OI|CI) allow ACE for
  the container SID, so the temporary file inherits it at creation and the
  same-directory rename keeps that DACL (a file moved in from elsewhere would
  keep its old one).  ``.claude`` is created without a mode on Windows, so it
  inherits the ACE as well.
* Landlock: the worker's rule is ``LANDLOCK_RULE_PATH_BENEATH`` on the home
  directory, which covers every inode created beneath it later.
* bubblewrap: the home is bind-mounted as a directory, so a rename inside it
  is visible in the sandbox (a file bind would pin the old inode).

Stdlib only, apart from function-local platform_io calls for the two platform
rules (creating ``.claude``, naming a Windows sharing denial).  Nothing here
prints, logs, returns or raises credential content: results are fixed reason
strings and exception type names.
"""

from __future__ import annotations

import contextlib
import errno
import json
import math
import os
import stat
from collections.abc import Callable, Mapping
from typing import Any

LOGIN_KEY = "claudeAiOauth"
REFRESH_TOKEN_KEY = "refreshToken"
EXPIRES_AT_KEY = "expiresAt"
CREDENTIAL_DIR = ".claude"
CREDENTIAL_FILE = ".credentials.json"
# Supervisor spec fields of a claude_cli launch; absolute paths only.
SPEC_SOURCE_KEY = "claude_login_source"
SPEC_HOME_KEY = "claude_login_home"
# While a claude_cli child runs: one stat of the host login per interval.
CHECK_INTERVAL_SECONDS = 0.5
# A login file is a few KiB; a larger file is not one and is never read whole.
MAX_LOGIN_BYTES = 1 << 20
_READ_CHUNK_BYTES = 64 * 1024
# expiresAt is epoch milliseconds; a smaller number is read as epoch seconds.
_EPOCH_MS_THRESHOLD = 1e11

KIND_PROJECTED = "projected"
KIND_UNKNOWN_SHAPE = "unknown_shape"
KIND_UNPARSEABLE = "unparseable"
# A login whose projection could not be serialised.  It carries no bytes:
# falling back to the raw file would hand the worker the refresh token.
KIND_UNPROJECTABLE = "unprojectable"

# Refusals: a symlink, junction or other reparse point from the worker home
# down to its copy, or a credential directory that is the host login's own.
REFUSED_HOME_LINK = "worker_home_link"
REFUSED_DIR_LINK = "credential_dir_link"
REFUSED_FILE_LINK = "credential_file_link"
REFUSED_HOST_DIR = "credential_dir_is_host_dir"
REFUSALS = frozenset(
    {REFUSED_HOME_LINK, REFUSED_DIR_LINK, REFUSED_FILE_LINK, REFUSED_HOST_DIR}
)
# A live update only keeps an existing copy current; it never creates one.
COPY_MISSING = "worker_copy_missing"

_REPARSE_POINT = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
_BINARY = getattr(os, "O_BINARY", 0)
_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)
_O_DIRECTORY = getattr(os, "O_DIRECTORY", 0)
_TEMP_FLAGS = os.O_WRONLY | os.O_CREAT | os.O_EXCL | _BINARY | _NOFOLLOW
# POSIX writes through a descriptor of the checked directory, so a directory
# swapped for a link after the check cannot redirect the write or the rename
# (``os.replace`` is missing from ``os.supports_dir_fd`` but takes the same
# descriptors as ``os.rename``).  Windows has no dir_fd: there every path part
# is checked again right before the rename, and the temporary file lives in
# the checked directory, so a later swap makes the rename miss, not land.
_DIR_FD_WRITES = bool(_O_DIRECTORY) and {os.open, os.rename, os.unlink} <= os.supports_dir_fd


def _parse_login(raw: bytes) -> tuple[bool, dict[str, Any] | None]:
    """``(parsed, login)``: whether ``raw`` is JSON, and its login object."""
    try:
        document = json.loads(raw)
    except (ValueError, RecursionError):
        return False, None
    login = document.get(LOGIN_KEY) if isinstance(document, dict) else None
    return True, (login if isinstance(login, dict) else None)


def project(raw: bytes) -> tuple[str, bytes]:
    """``(kind, bytes)`` of the worker copy for host login bytes ``raw``.

    A JSON object whose ``claudeAiOauth`` is an object becomes exactly that
    object without ``refreshToken``; every other top-level key is dropped.
    Any other JSON value, and bytes that are not JSON, come back unchanged:
    the byte copy every launch made before NF-2026-03205.
    """
    parsed, login = _parse_login(raw)
    if not parsed:
        return KIND_UNPARSEABLE, raw
    if login is None:
        return KIND_UNKNOWN_SHAPE, raw
    kept = {key: value for key, value in login.items() if key != REFRESH_TOKEN_KEY}
    try:
        data = json.dumps({LOGIN_KEY: kept}, separators=(",", ":")).encode("utf-8")
    except (ValueError, RecursionError):
        return KIND_UNPROJECTABLE, b""
    return KIND_PROJECTED, data


def expires_at_epoch(raw: bytes) -> float | None:
    """The login's ``expiresAt`` in epoch seconds, else None.

    A missing, non-numeric, non-finite or non-positive value is None, so a
    placeholder ``0`` never makes a login look permanently due.
    """
    value = (_parse_login(raw)[1] or {}).get(EXPIRES_AT_KEY)
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        seconds = float(value)
    except OverflowError:
        return None
    if not math.isfinite(seconds) or seconds <= 0:
        return None
    return seconds / 1000.0 if seconds > _EPOCH_MS_THRESHOLD else seconds


def login_signature(path: str | os.PathLike[str]) -> tuple[int, int] | None:
    """``(st_mtime_ns, st_size)`` of ``path`` from one ``stat``, else None."""
    try:
        info = os.stat(path)
    except (OSError, ValueError):
        return None
    return info.st_mtime_ns, info.st_size


def read_host_login(path: str | os.PathLike[str]) -> bytes:
    """The host login's bytes, at most :data:`MAX_LOGIN_BYTES`.

    Raises ``OSError`` for a missing, non-regular, oversized or unreadable
    file; no error text carries file content.
    """
    if not stat.S_ISREG(os.lstat(path).st_mode):
        raise OSError(errno.EINVAL, "claude login is not a regular file")
    fd = os.open(path, os.O_RDONLY | _BINARY | _NOFOLLOW)
    try:
        chunks: list[bytes] = []
        total = 0
        while chunk := os.read(fd, _READ_CHUNK_BYTES):
            total += len(chunk)
            if total > MAX_LOGIN_BYTES:
                raise OSError(errno.EFBIG, "claude login exceeds the size bound")
            chunks.append(chunk)
        return b"".join(chunks)
    finally:
        os.close(fd)


def _is_link(info: os.stat_result) -> bool:
    """A symlink, or on Windows a junction or any other reparse point."""
    return stat.S_ISLNK(info.st_mode) or bool(
        getattr(info, "st_file_attributes", 0) & _REPARSE_POINT
    )


def _make_credential_dir(path: str) -> None:
    # platform_io owns the rule: owner-only 0o700 on POSIX and no mode on
    # Windows, where CPython 3.13+ would turn 0o700 into a protected owner-only
    # DACL that the home's inherited AppContainer ACE could not reach.
    from . import platform_io

    platform_io.make_request_dir(path)


def _destination_check(
    home: str, host_dir: str, existing_only: bool = False
) -> tuple[str, tuple[int, int] | None]:
    """``("", identity)`` when ``home`` may receive a copy, else ``(reason, None)``.

    ``identity`` is the credential directory's ``(st_dev, st_ino)``.  A reason
    is one of :data:`REFUSALS`, :data:`COPY_MISSING` (``existing_only`` and no
    copy yet) or a failure worth retrying.  Every path part is examined with
    ``lstat``, so no link is followed; the only thing ever created is a
    missing credential directory inside ``home``, never with ``existing_only``.
    """
    try:
        info = os.lstat(home)
    except OSError as exc:
        return f"worker_home_unusable:{type(exc).__name__}", None
    if _is_link(info):
        return REFUSED_HOME_LINK, None
    if not stat.S_ISDIR(info.st_mode):
        return "worker_home_not_directory", None
    directory = os.path.join(home, CREDENTIAL_DIR)
    try:
        try:
            info = os.lstat(directory)
        except FileNotFoundError:
            if existing_only:
                return COPY_MISSING, None
            _make_credential_dir(directory)
            info = os.lstat(directory)
    except OSError as exc:
        return f"credential_dir_unusable:{type(exc).__name__}", None
    if _is_link(info):
        return REFUSED_DIR_LINK, None
    if not stat.S_ISDIR(info.st_mode):
        return "credential_dir_not_directory", None
    identity = (info.st_dev, info.st_ino)
    try:
        if os.path.samefile(directory, host_dir):
            return REFUSED_HOST_DIR, None
    except FileNotFoundError:
        pass
    except OSError as exc:
        return f"host_dir_unverifiable:{type(exc).__name__}", None
    try:
        info = os.lstat(os.path.join(directory, CREDENTIAL_FILE))
    except FileNotFoundError:
        return (COPY_MISSING, None) if existing_only else ("", identity)
    except OSError as exc:
        return f"credential_file_unusable:{type(exc).__name__}", None
    if _is_link(info):
        return REFUSED_FILE_LINK, None
    if not stat.S_ISREG(info.st_mode):
        return "credential_file_not_regular", None
    return "", identity


def write_worker_copy(
    home: str | os.PathLike[str],
    data: bytes,
    host_login: str | os.PathLike[str],
    *,
    replace: Callable[[str, str], object] = os.replace,
    existing_only: bool = False,
) -> str:
    """Atomically replace the worker home's login copy with ``data``.

    Returns ``""`` when written, else a short reason without content: one of
    :data:`REFUSALS`, ``destination_busy`` (a Windows sharing denial) or
    another failure.  Never raises ``OSError``, never removes the existing
    copy and never opens anything outside the worker's ``.claude`` directory
    for writing, so a refused or failed write leaves the host login
    untouched.  ``replace`` renames by path where no directory descriptor is
    used (Windows); the launch passes its bounded sharing-retry rename.  With
    ``existing_only`` a home without a copy gets none (:data:`COPY_MISSING`);
    a refusal is still reported first.
    """
    home_path = os.path.abspath(os.fspath(home))
    host_dir = os.path.dirname(os.path.abspath(os.fspath(host_login)))
    reason, identity = _destination_check(home_path, host_dir, existing_only)
    if reason:
        return reason
    directory = os.path.join(home_path, CREDENTIAL_DIR)
    temp_name = f".{CREDENTIAL_FILE}.{os.getpid()}.{os.urandom(6).hex()}.tmp"
    base = directory
    dir_fd: int | None = None
    temp_created = False
    try:
        if _DIR_FD_WRITES:
            dir_fd = os.open(directory, os.O_RDONLY | _O_DIRECTORY | _NOFOLLOW)
            base = ""
            info = os.fstat(dir_fd)
            if (info.st_dev, info.st_ino) != identity:
                return "credential_dir_changed"
        fd = os.open(os.path.join(base, temp_name), _TEMP_FLAGS, 0o600, dir_fd=dir_fd)
        temp_created = True
        try:
            view = memoryview(data)
            while view:
                view = view[os.write(fd, view) :]
            os.fsync(fd)
        finally:
            os.close(fd)
        reason, again = _destination_check(home_path, host_dir, existing_only)
        if reason:
            return reason
        if again != identity:
            return "credential_dir_changed"
        if dir_fd is not None:
            os.replace(temp_name, CREDENTIAL_FILE, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
        else:
            replace(
                os.path.join(directory, temp_name),
                os.path.join(directory, CREDENTIAL_FILE),
            )
        temp_created = False
        return ""
    except PermissionError as exc:
        from . import platform_io

        if platform_io.is_windows():
            return "destination_busy"
        return f"write_failed:{type(exc).__name__}"
    except OSError as exc:
        return f"write_failed:{type(exc).__name__}"
    finally:
        if temp_created:
            with contextlib.suppress(OSError):
                os.unlink(os.path.join(base, temp_name), dir_fd=dir_fd)
        if dir_fd is not None:
            os.close(dir_fd)


def spec_fields(
    host_login: str | os.PathLike[str], home: str | os.PathLike[str]
) -> dict[str, str]:
    """The supervisor spec fields that keep a claude_cli child's copy current."""
    return {
        SPEC_SOURCE_KEY: os.path.abspath(os.fspath(host_login)),
        SPEC_HOME_KEY: os.path.abspath(os.fspath(home)),
    }


class LiveLoginUpdater:
    """Keep a running claude_cli child's login copy equal to the host's projection.

    :meth:`check` costs one ``stat`` of the host login per interval and reads,
    projects and writes only after the login's ``(mtime_ns, size)`` changed.
    A missing, half-written or unreadable host file and a busy destination
    change nothing and are retried at a later check; nothing here removes the
    worker's copy, and :meth:`check` never raises.  Only a copy the launch
    projected is kept current: a worker home without one never receives a
    login it did not have.  The supervisor stops calling it once the child
    has ended, so the post-run credential scrub is never undone.
    """

    def __init__(
        self,
        host_login: str,
        home: str,
        *,
        now: float,
        interval: float = CHECK_INTERVAL_SECONDS,
    ) -> None:
        self._host_login = host_login
        self._home = home
        self._copy = os.path.join(home, CREDENTIAL_DIR, CREDENTIAL_FILE)
        self._interval = interval
        self._next_check = now + interval
        # The first check compares content: a login renewed between the launch's
        # read and its write leaves a newer copy of the older login.
        self._seen: tuple[int, int] | None = None
        self.updates = 0
        self.skipped = 0
        self.refused = 0
        self.failed = 0
        self.last_result = ""
        self.last_refusal = ""

    def check(self, now: float) -> None:
        """Project a changed host login into the worker home; never raises."""
        if now < self._next_check:
            return
        self._next_check = now + self._interval
        try:
            self._update()
        except Exception as exc:  # noqa: BLE001 - the supervisor loop must keep running
            self.failed += 1
            self.last_result = f"update_failed:{type(exc).__name__}"

    def _update(self) -> None:
        signature = login_signature(self._host_login)
        if signature == self._seen:
            return
        if signature is None:
            self._seen = None
            self._skip("host_login_missing")
            return
        try:
            raw = read_host_login(self._host_login)
        except OSError as exc:
            self._skip(f"host_login_unreadable:{type(exc).__name__}")
            return
        if login_signature(self._host_login) != signature:
            self._skip("host_login_changing")
            return
        kind, data = project(raw)
        if kind in (KIND_UNPARSEABLE, KIND_UNPROJECTABLE):
            # Half-written or not JSON: the last good copy stays until the
            # host login changes again.
            self._seen = signature
            self._skip(f"host_login_{kind}")
            return
        if self._copy_holds(data):
            self._seen = signature
            return
        reason = write_worker_copy(self._home, data, self._host_login, existing_only=True)
        if not reason:
            self._seen = signature
            self.updates += 1
            self.last_result = "updated"
        elif reason in REFUSALS:
            self._seen = signature
            self.refused += 1
            self.last_result = self.last_refusal = reason
        elif reason == COPY_MISSING:
            # Nothing to keep current; reported once per host change.
            self._seen = signature
            self._skip(reason)
        else:
            self.failed += 1
            self.last_result = reason

    def _copy_holds(self, data: bytes) -> bool:
        try:
            return read_host_login(self._copy) == data
        except OSError:
            return False

    def _skip(self, reason: str) -> None:
        self.skipped += 1
        self.last_result = reason

    def status(self) -> dict[str, Any]:
        """Counters and short reasons only -- never login content."""
        return {
            "updates": self.updates,
            "skipped": self.skipped,
            "refused": self.refused,
            "failed": self.failed,
            "last_result": self.last_result,
            "last_refusal": self.last_refusal,
        }


def updater_from_spec(spec: Mapping[str, Any], *, now: float) -> LiveLoginUpdater | None:
    """An updater for a claude_cli spec carrying both login fields, else None."""
    if spec.get("adapter_id") != "claude_cli":
        return None
    source = spec.get(SPEC_SOURCE_KEY)
    home = spec.get(SPEC_HOME_KEY)
    if not (
        isinstance(source, str)
        and isinstance(home, str)
        and os.path.isabs(source)
        and os.path.isabs(home)
    ):
        return None
    return LiveLoginUpdater(source, home, now=now, interval=CHECK_INTERVAL_SECONDS)
