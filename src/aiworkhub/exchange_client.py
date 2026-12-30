"""Client side of the AIWorkHub LAN exchange server (NF-2026-02841).

The server is ``exchange_server/aiworkhub_exchange.py``; the "API" section of its README
is the contract. It ships in neither the wheel nor the VSIX, so the few API names this
client needs are restated below and ``tests/test_exchange_client_nf02841.py`` asserts
each equals the server's own.

* Config: ``<repo>/.aiworkhub/runtime/exchange/client.json`` = ``{url, label, token,
  hub_id}``, kept in step by the VS Code extension and git-ignored with the rest of
  ``.aiworkhub/runtime``. A missing file or an empty url is OFF: every operation returns
  ``{ok: false, error: "exchange_disabled"}``, writes nothing and opens no socket.
  Anything else malformed refuses by name, still before any socket.
* Shared address and key: with ``"shared": true`` in that file, ``url`` and ``token`` come
  from the computer's one ``<home>/.aiworkhub/exchange/client.json`` = ``{url, token}``
  instead; any url/token in the repository file is ignored, ``hub_id`` and ``label`` stay
  the repository's. It is read afresh on every ``load_config`` and checked like the
  repository's file (every folder below the home folder a real directory, a regular file of
  at most MAX_CONFIG_BYTES, a JSON object); this module only READS it, never writes it. A
  missing file or folder, or an empty url, is OFF as above; one that cannot be used
  refuses as ``exchange_machine_config_unsafe`` / ``exchange_machine_config_invalid`` so
  the owner knows which file to repair. A generated hub_id goes to the repository file
  only, never the machine url or token. No reply names the token or the home folder.
* ``hub_id`` is random (``secrets.token_hex(8)``), generated once and persisted; the
  default label is ``"hub-" + hub_id[:8]``. Neither is ever derived from the repository's
  name or a path: the repository is public, hosted names are private.
* client.json holds the token, so it is written owner-only: mode 0o600 on POSIX; on
  Windows, where mode bits grant nothing, icacls gives the still-empty temp file one ACE
  for the current user and drops every inherited one before the token is written
  (``exchange_client_acl_failed`` otherwise). Every directory this module reads
  client.json from or writes into must be a real directory inside the repository: each
  component from the repository root down is checked, and none may be a symlink or
  junction.
* ``push_report`` fills hub_id, the signature and the package version and runs the
  ``private_names`` guard over the report and the hello before any network call: a hit
  sends nothing. Then one hello per process and the report.
* ``pull_problems`` validates and encodes every pulled problem before it writes any, each
  to ``.aiworkhub/runtime/exchange/inbox/<casefolded problem_id>.json``; it rewrites a row
  only when it changed and flags a private-name hit in the row instead of dropping it.
  Its reply holds counts only, plus the server's ``truncated`` flag.
* ``confirm_fix`` posts one verdict for this hub and package version.
* ``report_status`` posts a problem's ``pulled``/``converted``/``rejected`` status (RM-70).
  The developer hub's pull marks each newly pulled problem ``pulled``; the NeedFix store
  reports ``converted``/``rejected`` for a NeedFix whose provenance names the problem
  (``EXCHANGE_PROBLEM_KEY``). Best effort: a failure is named in sync_status.json
  (``status_error``) and never raised.
* The closed loop (``sync``): the developer hub (``aiworkhub_source_repo``) imports pulled
  problems as NeedFix rows and returns the shipped fix, see ``exchange_loop``; a member
  lists only its own reported problems (``reported.json``) fixed in a version it runs.

``_request`` is the one transport: one attempt under one 5 s deadline, no retry, no
redirect, no proxy, http/https only, replies capped at 1 MiB. Each connect attempt gets
the time left as its timeout, and once a connection exists a watchdog shuts it down at
the deadline (``exchange_timeout``). On POSIX that shutdown wakes whatever read is
blocked, so the deadline is a hard bound on the TLS handshake, sending, the status line,
the headers and the body, an error body included. On Windows a shutdown does not wake a
read already blocked: each blocking read ends at its socket timeout -- the time left at
connect for the steps before the body, the time left re-armed before each body read --
or when its next byte meets the shut-down socket, so there a call can run up to one
connect-time timeout past the deadline. Resolving a host name comes before any socket
exists and only the system resolver bounds it. The token travels in the Authorization
header only: no reply or exception text built here carries it, and nothing here logs.
"""

from __future__ import annotations

import contextlib
import ctypes
import errno
import hashlib
import http.client
import json
import math
import os
import re
import secrets
import socket
import stat
import subprocess
import threading
import time
import urllib.error
import urllib.request
from collections import Counter, OrderedDict
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from . import platform_io, private_names
from ._version import __version__

__all__ = [
    "PROBLEM_STATUSES",
    "REPORTABLE_STATUSES",
    "EXCHANGE_PROBLEM_KEY",
    "exchange_problem_id_of",
    "report_status",
    "VERDICTS",
    "REPORT_FIELDS",
    "ExchangeConfig",
    "config_path",
    "inbox_dir",
    "load_config",
    "normalize_conditions",
    "signature",
    "push_report",
    "pull_problems",
    "say_hello",
    "sync",
    "confirm_fix",
    "inbox_summary",
    "hello_cache_info",
]

EXCHANGE_PARTS: tuple[str, ...] = (".aiworkhub", "runtime", "exchange")
CONFIG_NAME = "client.json"
# The computer's one address and key, <home>/.aiworkhub/exchange/client.json, which a
# repository joins with SHARED_KEY true; the test pins both to the shared fixture.
MACHINE_PARTS: tuple[str, ...] = (".aiworkhub", "exchange")
SHARED_KEY = "shared"
# sync() records its last outcome here, beside client.json; it never holds the token.
SYNC_STATUS_NAME = "sync_status.json"
# Three small ledgers beside client.json, each {casefolded problem id: {...}} and none ever
# holding the token: handled.json (confirm_fix: verdict, version, at), reported.json
# (push_report: at -- the problems THIS hub sent) and imported.json (the developer hub's
# exchange_loop: digest, needfix_id or held, at, fixed_in). One reader/writer serves all.
HANDLED_NAME = "handled.json"
REPORTED_NAME = "reported.json"
IMPORTED_NAME = "imported.json"
# A ledger file larger than this reads as empty; rows past the entry cap are evicted,
# the oldest "at" first. An imported row (a 64 hex digest) is the largest.
MAX_LEDGER_BYTES = 4 * 1024 * 1024
MAX_LEDGER_ENTRIES = 4096
MAX_HANDLED_ENTRIES = 4096
# A member asks for its fixed problems at the server's largest page.
FIXED_QUERY_LIMIT = 500
_SEMVER_RE = re.compile(r"[0-9]{1,9}\.[0-9]{1,9}\.[0-9]{1,9}")
# A pull's reply is capped at 1 MiB (MAX_RESPONSE_BYTES); one indented inbox row may exceed it.
MAX_INBOX_FILE_BYTES = 2 * 1024 * 1024
# The manager tool that posts a verdict; tests assert the server registers it.
CONFIRM_TOOL = "aiworkhub_manager_exchange_confirm"
INBOX_NAME = "inbox"
INBOX_RELATIVE = "/".join((*EXCHANGE_PARTS, INBOX_NAME))
INBOX_SCHEMA_ID = "aiworkhub.exchange_inbox_problem.v1"
API_PREFIX = "/api/v1"

TIMEOUT_SECONDS = 5.0
MAX_RESPONSE_BYTES = 1024 * 1024
MAX_ERROR_BODY_BYTES = 4096
# A body is read one system call of at most this many bytes at a time.
READ_CHUNK_BYTES = 64 * 1024
MAX_CONFIG_BYTES = 64 * 1024
MAX_DETAIL_CHARS = 200
HELLO_CACHE_LIMIT = 16
# icacls gets this long to make client.json's temp file owner-only on Windows. Process
# start alone can exceed a few seconds on a saturated host (NF-2026-02947); a timeout
# still refuses (fail-closed), so the bound only has to tolerate load.
ACL_TIMEOUT_SECONDS = 30
# Every file this module writes is created with this mode; client.json, which holds the
# token, is made owner-only on Windows too (_write_atomic).
FILE_MODE = 0o600
# Windows grants access by ACL, not by mode bits: owner-only there means icacls.
_OWNER_ONLY_BY_ACL = platform_io.is_windows()

# The server's API vocabulary, restated because the server is not importable from the
# package; the test pins each one to the server's own definition.
PROBLEM_STATUSES = ("new", "pulled", "converted", "rejected", "fixed")
# The statuses this hub reports back (a named subset of PROBLEM_STATUSES; a test pins it).
REPORTABLE_STATUSES = ("pulled", "converted", "rejected")
# The provenance key a NeedFix made from an inbox row carries; exchange_problem_id_of reads it.
EXCHANGE_PROBLEM_KEY = "exchange_problem_id"
# _request refusals that mean the hub cannot be reached: further calls would only wait again.
TRANSPORT_ERRORS = frozenset({"exchange_unreachable", "exchange_timeout"})
VERDICTS = ("confirmed_fixed", "still_present", "not_observed")
REPORT_FIELDS = (
    "hub_id",
    "signature",
    "title",
    "tool",
    "kind",
    "severity",
    "aiworkhub_version",
    "conditions",
    "measured",
    "unmeasured",
    "opinion",
    "related_signatures",
)
HUB_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,127}")
TOKEN_RE = re.compile(r"[\x21-\x7e]{16,4096}")
MAX_LABEL_CHARS = 200

# push_report fills these three fields; a caller supplies the others.
CLIENT_FILLED_FIELDS = ("hub_id", "signature", "aiworkhub_version")
CALLER_FIELDS = tuple(name for name in REPORT_FIELDS if name not in CLIENT_FILLED_FIELDS)
CALLER_REQUIRED_FIELDS = ("title", "tool", "kind", "severity")

PROBLEM_ID_RE = re.compile(r"[A-Za-z0-9_-]{1,64}")
_URL_TEXT_RE = re.compile(r"[\x21-\x7e]+")
_DRIVE_LETTER_RE = re.compile(r"(?<![A-Za-z0-9])[A-Za-z]:")
# Windows device names: an inbox file named after one would not be a file.
_RESERVED_STEMS = frozenset(
    {"con", "prn", "aux", "nul"}
    | {f"com{number}" for number in range(1, 10)}
    | {f"lpt{number}" for number in range(1, 10)}
)


@dataclass(frozen=True)
class ExchangeConfig:
    """A usable client.json: base url without a trailing slash, label, token, hub_id."""

    url: str
    label: str
    token: str = field(repr=False)
    hub_id: str


def _refusal(error: str, detail: str = "") -> dict[str, Any]:
    reply: dict[str, Any] = {"ok": False, "error": error}
    if detail:
        reply["detail"] = detail[:MAX_DETAIL_CHARS]
    return reply


def _disabled() -> dict[str, Any]:
    return {"ok": False, "error": "exchange_disabled"}


def config_path(repo: str | os.PathLike[str]) -> Path:
    """``<repo>/.aiworkhub/runtime/exchange/client.json``."""

    return Path(repo).joinpath(*EXCHANGE_PARTS, CONFIG_NAME)


def inbox_dir(repo: str | os.PathLike[str]) -> Path:
    """``<repo>/.aiworkhub/runtime/exchange/inbox``."""

    return Path(repo).joinpath(*EXCHANGE_PARTS, INBOX_NAME)


# -- files -------------------------------------------------------------------------------


class _NotAFile(Exception):
    """A path _read_capped will not read: a symlink or junction, or not a regular file."""


# Reads open with O_NOFOLLOW where the platform has it, so a final symlink fails the open
# instead of being followed, and with O_NONBLOCK on POSIX, so opening a FIFO returns at
# once. Windows has neither flag.
_READ_FLAGS = (
    os.O_RDONLY
    | getattr(os, "O_BINARY", 0)
    | getattr(os, "O_NOFOLLOW", 0)
    | getattr(os, "O_NONBLOCK", 0)
)
# What open(2) answers O_NOFOLLOW on a final symlink: ELOOP, or EMLINK on FreeBSD.
_NOFOLLOW_ERRNOS = frozenset({errno.ELOOP, errno.EMLINK} if hasattr(os, "O_NOFOLLOW") else ())


def _read_capped(path: Path, limit: int) -> bytes | None:
    """The bytes of the regular file ``path``, or None when it holds more than ``limit``.

    Only a regular file is read, and never through a link, so a link to a FIFO, a device
    or the stdio protocol stream (``/dev/stdin``) is refused, not read. _NotAFile is
    raised before anything is opened when ``path`` is a symlink or junction (_is_link) or
    lstat finds no regular file there -- a directory, a FIFO, a device -- which is the
    VS Code extension's own lstat refusal; when the open meets a symlink swapped in since
    (O_NOFOLLOW; Windows has none, so there the check before the open stands alone); and
    when the opened descriptor is not a regular file (fstat). On POSIX the open is
    O_NONBLOCK, so a FIFO swapped in cannot stall it before fstat refuses it. Any other
    OSError propagates, FileNotFoundError included.
    """

    if _is_link(path) or not stat.S_ISREG(os.lstat(path).st_mode):
        raise _NotAFile
    try:
        descriptor = os.open(path, _READ_FLAGS)
    except OSError as exc:
        if exc.errno in _NOFOLLOW_ERRNOS:
            raise _NotAFile from None
        raise
    try:
        if not stat.S_ISREG(os.fstat(descriptor).st_mode):
            raise _NotAFile
        chunks: list[bytes] = []
        size = 0
        while size <= limit:
            chunk = os.read(descriptor, limit + 1 - size)
            if not chunk:
                break
            chunks.append(chunk)
            size += len(chunk)
    finally:
        os.close(descriptor)
    return None if size > limit else b"".join(chunks)


def _json_bytes(payload: Any) -> bytes:
    return (json.dumps(payload, indent=2, sort_keys=True, ensure_ascii=False) + "\n").encode(
        "utf-8"
    )


def _is_link(path: Path) -> bool:
    """True when ``path`` is a symlink or a reparse point such as a Windows junction.

    ``os.lstat`` does not follow the link, so a junction keeps its
    FILE_ATTRIBUTE_REPARSE_POINT (``os.stat`` would report the target's attributes). A
    path that exists but cannot be examined counts as a link: the check fails closed.
    """

    if os.path.islink(path):
        return True
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        return False
    except OSError:
        return True
    return bool(getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT)


def _contained_dir(root: Path, parts: tuple[str, ...], *, create: bool = True) -> Path | None:
    """``root/<parts>`` as a real directory inside ``root``, created as needed; None if not.

    Each component below ``root`` is checked before it is created or entered -- ``mkdir``
    itself would follow a planted symlink or junction -- and the result must resolve to
    ``realpath(root)/<parts>``. With ``create`` false nothing is created: a missing
    component raises FileNotFoundError instead, so a reader can tell absent from unsafe.
    OSError from creating a component propagates.
    """

    current = root
    for part in parts:
        current = current / part
        if _is_link(current):
            return None
        if create:
            with contextlib.suppress(FileExistsError):
                current.mkdir()
        elif not os.path.lexists(current):
            raise FileNotFoundError(errno.ENOENT, "exchange_directory_missing", part)
        if _is_link(current) or not current.is_dir():
            return None
    expected = os.path.join(os.path.realpath(root), *parts)
    if os.path.normcase(os.path.realpath(current)) != os.path.normcase(expected):
        return None
    return current


class _AclRefused(Exception):
    """icacls could not make a new file owner-only; the cause names no path or secret."""


def _icacls_program() -> str:
    """System32's icacls.exe by absolute path: Windows looks a bare program name up in the
    current directory -- often a checkout -- before System32."""

    system_root = os.environ.get("SystemRoot", "")
    if not system_root:
        raise _AclRefused("system_root_unset")
    return os.path.join(system_root, "System32", "icacls.exe")


# UNLEN + 1: the longest account name GetUserNameW returns, with its terminating NUL.
_USER_NAME_CHARS = 257


def _process_user() -> str:
    """The account name of this process's token, as advapi32's GetUserNameW returns it.

    It is the call libuv's os.userInfo() makes, so this module and the VS Code extension
    grant the same principal. The environment (USERNAME, LOGNAME, USER, LNAME) is never
    read: whoever sets it would choose who gets the ACE. Fails closed with
    _AclRefused("user_unknown:<cause>").
    """

    try:
        advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
        size = ctypes.c_uint32(_USER_NAME_CHARS)
        name = ctypes.create_unicode_buffer(_USER_NAME_CHARS)
        if not advapi32.GetUserNameW(name, ctypes.byref(size)):
            raise _AclRefused(f"user_unknown:winerror_{ctypes.get_last_error()}")
    except (AttributeError, OSError) as exc:
        raise _AclRefused(f"user_unknown:{type(exc).__name__}") from None
    if not name.value:
        raise _AclRefused("user_unknown:empty_name")
    return name.value


def _restrict_to_owner(path: Path) -> None:
    """Windows: replace every ACE of ``path`` with one granting this process's account
    (_process_user) full control (``icacls <path> /inheritance:r /grant:r <user>:F``);
    _AclRefused on any failure, a non-zero exit included."""

    program = _icacls_program()
    argv = [program, str(path), "/inheritance:r", "/grant:r", f"{_process_user()}:F"]
    try:
        completed = subprocess.run(
            argv,
            shell=False,
            timeout=ACL_TIMEOUT_SECONDS,
            check=False,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            **platform_io.background_process_launch_kwargs(),
        )
    except subprocess.TimeoutExpired:
        raise _AclRefused(f"icacls_timeout:limit_{ACL_TIMEOUT_SECONDS}_seconds") from None
    except OSError as exc:
        raise _AclRefused(f"icacls_unavailable:{type(exc).__name__}") from None
    if completed.returncode != 0:
        raise _AclRefused(f"icacls_exit_{completed.returncode}")


def _write_atomic(path: Path, data: bytes, *, owner_only: bool = False) -> None:
    """Write ``data`` to ``path`` through a sibling temp file and one rename.

    The temp file is created with FILE_MODE, so on POSIX the bytes never exist with wider
    permissions and nothing is chmod-ed afterwards. Mode bits grant nothing on Windows, so
    for ``owner_only`` (client.json, which holds the token) the temp file is created empty,
    icacls replaces its inherited ACEs with one for the current user, and only then are the
    bytes written, through the descriptor still open. When icacls fails the temp file is
    deleted and _AclRefused raised: no token byte ever lands in a file that inherits the
    directory's ACL. The caller checks the directory first (_contained_dir).
    """

    temp = path.with_name(f".{path.name}.{os.getpid()}.{secrets.token_hex(6)}.tmp")
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0)
    descriptor = os.open(temp, flags, FILE_MODE)
    try:
        with os.fdopen(descriptor, "wb") as handle:
            if owner_only and _OWNER_ONLY_BY_ACL:
                _restrict_to_owner(temp)
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        platform_io.atomic_replace(temp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(temp)
        raise


# -- config ------------------------------------------------------------------------------

# Serializes the read, hub_id generation and write-back of client.json in this process.
_CONFIG_LOCK = threading.Lock()
# Serializes the read-modify-write of every ledger file in this process.
_LEDGER_LOCK = threading.Lock()


def _text_field(data: Mapping[str, Any], name: str) -> str | None:
    """A config string, stripped; "" when absent or null; None when it is not a string."""

    value = data.get(name)
    if value is None:
        return ""
    return value.strip() if isinstance(value, str) else None


def _base_url(url: str) -> str | None:
    """``url`` without a trailing slash when it is a usable http(s) base, else None.

    A ``?`` or ``#`` anywhere refuses it, even with nothing after it. The VS Code
    extension's exchangeUrlUsable must answer alike: tests/fixtures/exchange_url_cases.json
    is the one table of cases both test suites assert.
    """

    if _URL_TEXT_RE.fullmatch(url) is None or "?" in url or "#" in url:
        return None
    try:
        parts = urlsplit(url)
        _ = parts.port  # a malformed port raises ValueError here
    except ValueError:
        return None
    if parts.scheme.lower() not in ("http", "https") or not parts.hostname:
        return None
    if parts.username is not None:
        return None
    return url.rstrip("/")


def _token_ok(token: str) -> bool:
    """The server's token rule; the extension's exchangeTokenValid answers the same fixture."""

    return TOKEN_RE.fullmatch(token) is not None


def _read_config(path: Path) -> tuple[dict[str, Any] | None, dict[str, Any]]:
    """``(parsed client.json, {})``, or ``(None, the refusal)``."""

    try:
        raw = _read_capped(path, MAX_CONFIG_BYTES)
    except FileNotFoundError:
        return None, _disabled()
    except _NotAFile:
        # The VS Code extension's reader refuses the same file with the same cause.
        return None, _refusal("exchange_client_config_invalid", "not_a_file")
    except OSError as exc:
        return None, _refusal("exchange_client_config_invalid", f"unreadable:{type(exc).__name__}")
    if raw is None:
        return None, _refusal(
            "exchange_client_config_invalid", f"too_large:limit_{MAX_CONFIG_BYTES}_bytes"
        )
    try:
        data = json.loads(raw.decode("utf-8"))
    except UnicodeDecodeError:
        return None, _refusal("exchange_client_config_invalid", "not_utf8")
    except RecursionError:
        return None, _refusal("exchange_client_config_invalid", "json_too_deep")
    except ValueError:
        return None, _refusal("exchange_client_config_invalid", "json_syntax")
    if not isinstance(data, dict):
        return None, _refusal("exchange_client_config_invalid", "not_an_object")
    return data, {}


def _unsafe_config() -> dict[str, Any]:
    return _refusal(
        "exchange_client_config_unsafe",
        "/".join(EXCHANGE_PARTS) + " must be a real directory inside the repository, "
        "not under a symlink or junction",
    )


def _home() -> Path:
    """The home folder; the one place it is read, so a test can replace it."""

    return Path.home()


def _machine_config() -> tuple[dict[str, str] | None, dict[str, Any]]:
    """``({url, token}, {})`` from the machine file, or ``(None, the reply)``.

    The reply is ``exchange_disabled`` for a missing file or folder or an empty url, else a
    refusal named ``exchange_machine_config_*`` with the repository file's details. It never
    carries the token or the home folder's path, and nothing is created or written.
    """

    try:
        directory = _contained_dir(_home(), MACHINE_PARTS, create=False)
    except FileNotFoundError:
        return None, _disabled()
    except (OSError, RuntimeError) as exc:
        return None, _refusal("exchange_machine_config_invalid", f"unreadable:{type(exc).__name__}")
    if directory is None:
        return None, _refusal(
            "exchange_machine_config_unsafe",
            "~/" + "/".join(MACHINE_PARTS) + " must be a real directory under the home "
            "folder, not under a symlink or junction",
        )
    data, refusal = _read_config(directory / CONFIG_NAME)
    if data is None:
        if refusal.get("error") == "exchange_client_config_invalid":
            refusal = {**refusal, "error": "exchange_machine_config_invalid"}
        return None, refusal
    url = _text_field(data, "url")
    if url is None:
        return None, _refusal("exchange_machine_config_invalid", "url_not_a_string")
    if not url:
        return None, _disabled()
    token = _text_field(data, "token")
    if token is None:
        return None, _refusal("exchange_machine_config_invalid", "token_not_a_string")
    return {"url": url, "token": token}, {}


def _write_config(root: Path, data: Mapping[str, Any]) -> dict[str, Any]:
    """Persist client.json owner-only inside its checked directory: ``{}`` or the refusal."""

    try:
        encoded = _json_bytes(data)
    except (UnicodeEncodeError, RecursionError):
        return _refusal("exchange_client_config_invalid", "unencodable")
    try:
        directory = _contained_dir(root, EXCHANGE_PARTS)
        if directory is None:
            return _unsafe_config()
        _write_atomic(directory / CONFIG_NAME, encoded, owner_only=True)
    except _AclRefused as exc:
        return _refusal("exchange_client_acl_failed", str(exc))
    except OSError as exc:
        return _refusal("exchange_client_config_unwritable", type(exc).__name__)
    return {}


def _parse_config(
    root: Path, data: dict[str, Any], machine: Mapping[str, str] | None = None
) -> ExchangeConfig | dict[str, Any]:
    # ``data`` is the repository's file; ``machine`` ({url, token}) replaces its url and token.
    source = data if machine is None else {**data, **machine}
    url = _text_field(source, "url")
    if url is None:
        return _refusal("exchange_client_config_invalid", "url_not_a_string")
    if not url:
        return _disabled()
    base = _base_url(url)
    if base is None:
        return _refusal(
            "exchange_url_invalid",
            "the url must be http:// or https://host[:port][/path] without credentials, "
            "query or fragment",
        )
    token = _text_field(source, "token")
    if token is None:
        return _refusal("exchange_client_config_invalid", "token_not_a_string")
    if not token:
        return _refusal(
            "exchange_token_missing",
            "store it with the VS Code command AIWorkHub: Set Exchange Server Token",
        )
    if not _token_ok(token):
        return _refusal(
            "exchange_token_invalid",
            "the token must be 16..4096 printable ASCII characters without whitespace",
        )
    hub_id = _text_field(data, "hub_id")
    if hub_id is None or (hub_id and HUB_ID_RE.fullmatch(hub_id) is None):
        return _refusal("exchange_client_config_invalid", "hub_id_malformed")
    label = _text_field(data, "label")
    if label is None:
        return _refusal("exchange_client_config_invalid", "label_not_a_string")
    if len(label) > MAX_LABEL_CHARS:
        return _refusal("exchange_client_config_invalid", f"label_too_long:limit_{MAX_LABEL_CHARS}")
    if not hub_id:
        hub_id = secrets.token_hex(8)
        refused = _write_config(root, {**data, "hub_id": hub_id})
        if refused:
            return refused
    return ExchangeConfig(url=base, label=label or f"hub-{hub_id[:8]}", token=token, hub_id=hub_id)


def load_config(repo: str | os.PathLike[str]) -> ExchangeConfig | dict[str, Any]:
    """The usable config, or the refusal an operation returns instead of opening a socket.

    No client.json, or an empty url: ``exchange_disabled``, and nothing is written. Every
    component from the repository root down -- ``.aiworkhub``, ``runtime``, ``exchange``
    -- must be a real directory, never a symlink or junction, before client.json is read
    (``exchange_client_config_unsafe``); client.json itself must be a regular file. A
    file that cannot be read or parsed (``exchange_client_config_invalid``), a url that is
    not http(s), a missing or malformed token, a malformed hub_id or an oversized label
    each refuse by name. A missing hub_id is generated and persisted here, once:
    owner-only and only inside a real ``.aiworkhub/runtime/exchange`` directory
    (``exchange_client_acl_failed`` / ``exchange_client_config_unsafe`` otherwise).

    ``"shared"`` in client.json: absent or false leaves all of the above as is and never
    looks at the home folder; true takes url and token from the machine file
    ``<home>/.aiworkhub/exchange/client.json`` (read again on every call; see
    ``_machine_config`` for its replies) and ignores any url/token in the repository file;
    anything else is ``exchange_client_config_invalid`` / ``shared_not_a_boolean``. The
    generated hub_id is written to the repository file only.
    """

    root = Path(repo)
    with _CONFIG_LOCK:
        try:
            directory = _contained_dir(root, EXCHANGE_PARTS, create=False)
        except FileNotFoundError:
            return _disabled()
        except OSError as exc:
            return _refusal("exchange_client_config_invalid", f"unreadable:{type(exc).__name__}")
        if directory is None:
            return _unsafe_config()
        data, refusal = _read_config(directory / CONFIG_NAME)
        if data is None:
            return refusal
        shared = data.get(SHARED_KEY, False)
        if not isinstance(shared, bool):
            return _refusal("exchange_client_config_invalid", "shared_not_a_boolean")
        if not shared:
            return _parse_config(root, data)
        machine, refusal = _machine_config()
        if machine is None:
            return refusal
        return _parse_config(root, data, machine)


# -- report body -------------------------------------------------------------------------


def _looks_like_path(text: str) -> bool:
    return "/" in text or "\\" in text or _DRIVE_LETTER_RE.search(text) is not None


def normalize_conditions(conditions: Any) -> tuple[dict[str, str] | None, str]:
    """``conditions`` as the server stores them (string to string), or None and the cause.

    Values must be scalars: a string is kept, a bool, int or finite float becomes its JSON
    text, so ``3`` and ``"3"`` sign alike. A key or value that looks like a path (a ``/``,
    a ``\\`` or a drive letter) is refused: a path names the machine and often the
    project. A cause names the position, never the text.
    """

    if conditions is None:
        return {}, ""
    if not isinstance(conditions, Mapping):
        return None, "conditions_not_an_object"
    normalized: dict[str, str] = {}
    for index, (key, value) in enumerate(conditions.items()):
        where = f"conditions[{index}]"
        if not isinstance(key, str) or not key.strip():
            return None, f"{where}:key_not_a_non_empty_string"
        if _looks_like_path(key):
            return None, f"{where}:key_looks_like_a_path"
        if isinstance(value, str):
            text = value
        elif isinstance(value, (bool, int)) or (isinstance(value, float) and math.isfinite(value)):
            text = json.dumps(value)
        else:
            return None, f"{where}:value_not_a_scalar"
        if _looks_like_path(text):
            return None, f"{where}:value_looks_like_a_path"
        normalized[key] = text
    return normalized, ""


def _digest(tool: str, kind: str, conditions: Mapping[str, str]) -> str:
    canonical = json.dumps(conditions, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(f"{tool}\n{kind}\n{canonical}".encode("utf-8")).hexdigest()


def _unencodable(texts: Mapping[str, Any]) -> str:
    """``<name>_not_utf8`` for the first of ``texts`` UTF-8 cannot encode -- a lone
    surrogate -- or ""; the cause names the field, never the text."""

    for name, text in texts.items():
        try:
            str(text).encode("utf-8")
        except UnicodeEncodeError:
            return f"{name}_not_utf8"
    return ""


def _wire_bytes(payload: Any) -> bytes:
    """``payload`` as the compact UTF-8 JSON a request sends: TypeError, ValueError
    (UnicodeEncodeError for a lone surrogate, a NaN) or RecursionError when it cannot be."""

    return json.dumps(
        payload, ensure_ascii=False, allow_nan=False, separators=(",", ":")
    ).encode("utf-8")


def signature(tool: str, kind: str, conditions: Mapping[str, Any]) -> str:
    """sha256 hex of ``tool + "\\n" + kind + "\\n" + json.dumps(conditions, sort_keys=True,
    separators=(",", ":"))`` over the normalized conditions. ValueError names a refused
    condition, or a tool or kind UTF-8 cannot encode (``tool_not_utf8``,
    ``kind_not_utf8``), never the text itself. Tool and kind are stripped first, as
    push_report strips them, so both entry points sign one report alike.
    """

    cause = _unencodable({"tool": tool, "kind": kind})
    if cause:
        raise ValueError(cause)
    normalized, cause = normalize_conditions(conditions)
    if normalized is None:
        raise ValueError(cause)
    return _digest(str(tool).strip(), str(kind).strip(), normalized)


def _report_body(hub_id: str, report: Any) -> tuple[dict[str, Any] | None, str]:
    """The README report body for ``report``, or None and the cause.

    A required text UTF-8 cannot encode is refused by field (``<name>_not_utf8``), and so
    is a body that cannot be sent as UTF-8 JSON (``report_not_utf8``,
    ``report_not_json:<type>``): here, before the private-names scan, the hello or any
    socket.
    """

    if not isinstance(report, Mapping):
        return None, "report_not_an_object"
    unknown = sorted(str(key) for key in report if key not in CALLER_FIELDS)
    if unknown:
        return None, "unknown_fields:" + ",".join(unknown)
    texts: dict[str, str] = {}
    for name in CALLER_REQUIRED_FIELDS:
        value = report.get(name)
        if not isinstance(value, str) or not value.strip():
            return None, f"{name}_missing_or_blank"
        texts[name] = value.strip()
    cause = _unencodable(texts)
    if cause:
        return None, cause
    if "measured" in report and "unmeasured" in report:
        return None, "measured_and_unmeasured_are_exclusive"
    if "unmeasured" in report and report["unmeasured"] is not True:
        return None, "unmeasured_must_be_true"
    conditions, cause = normalize_conditions(report.get("conditions"))
    if conditions is None:
        return None, cause
    body: dict[str, Any] = {
        "hub_id": hub_id,
        "signature": _digest(texts["tool"], texts["kind"], conditions),
        **texts,
        "aiworkhub_version": __version__,
        "conditions": conditions,
    }
    if "measured" in report:
        body["measured"] = report["measured"]
    else:
        # No measurement is reported as such, never as a zero cost.
        body["unmeasured"] = True
    body["opinion"] = report.get("opinion", "")
    body["related_signatures"] = report.get("related_signatures", [])
    try:
        _wire_bytes(body)
    except UnicodeEncodeError:
        return None, "report_not_utf8"
    except (TypeError, ValueError, RecursionError) as exc:
        return None, f"report_not_json:{type(exc).__name__}"
    return body, ""


# -- transport ---------------------------------------------------------------------------


class _RefuseRedirect(urllib.request.HTTPRedirectHandler):
    """Every 30x is answered as an HTTPError: a request, and its token, never follow one."""

    def redirect_request(self, *args: Any, **kwargs: Any) -> None:
        return None


class _Deadline:
    """One request's deadline, TIMEOUT_SECONDS from its start, over every network step.

    ``connect`` is the connection's socket factory (HTTPConnection's
    ``_create_connection``): each resolved address gets the time left as its connect
    timeout, so connecting ends by the deadline, and a connected socket is handed on only
    once this watch holds a duplicate of it. That time left stays the socket's timeout
    for every blocking step before the body, whose reads re-arm it (_read_body). Inside
    ``watchdog()`` a threading.Timer fires at the deadline, shuts every watched
    connection down (SHUT_RDWR) and sets ``cut``. On POSIX the shutdown wakes whatever
    the request is blocked in -- the TLS handshake, sending, the status line, a header or
    the body -- so the deadline is a hard bound. On Windows a shutdown does not wake a
    receive already blocked: it ends at its socket timeout or when its next byte meets
    the shut-down socket, so there the bound is the deadline plus at most one
    connect-time timeout. The duplicates are this watch's own descriptors, closed only
    after the timer is cancelled, so the watchdog never acts on a descriptor that
    http.client has closed and the system may have reused. One timer thread per request,
    alive until the deadline or the reply, whichever comes first.
    """

    def __init__(self, seconds: float) -> None:
        self.at = time.monotonic() + seconds
        self.cut = False
        self._lock = threading.Lock()
        self._watched: list[socket.socket] = []
        self._armed = False
        self._fired = False

    def remaining(self) -> float:
        return self.at - time.monotonic()

    def connect(
        self, address: tuple[str, int], _timeout: object = None, source_address: Any = None
    ) -> socket.socket:
        """``socket.create_connection`` one resolved address at a time, each attempt given
        the time left; the first socket that connects is watched and returned."""

        host, port = address
        error: OSError = OSError("getaddrinfo returned no address")
        for *_, sockaddr in socket.getaddrinfo(host, port, 0, socket.SOCK_STREAM):
            remaining = self.remaining()
            if remaining <= 0:
                error = TimeoutError("exchange_deadline")
                break
            try:
                connected = socket.create_connection(sockaddr[:2], remaining, source_address)
            except OSError as exc:
                error = exc
                continue
            return self._watch(connected)
        raise error

    def _watch(self, connected: socket.socket) -> socket.socket:
        """``connected`` once the watch holds its duplicate; closed and refused otherwise."""

        try:
            duplicate = connected.dup()
        except BaseException:
            connected.close()
            raise
        with self._lock:
            watching = self._armed and not self._fired
            if watching:
                self._watched.append(duplicate)
            fired = self._fired
            if fired:
                self.cut = True  # connected only as the deadline passed
        if watching:
            return connected
        duplicate.close()
        connected.close()
        if fired:
            raise TimeoutError("exchange_deadline")
        raise OSError("exchange_watchdog_not_armed")

    def _fire(self) -> None:
        with self._lock:
            if not self._armed:
                return
            self._fired = True
            for duplicate in self._watched:
                self.cut = True
                with contextlib.suppress(OSError):
                    duplicate.shutdown(socket.SHUT_RDWR)

    @contextlib.contextmanager
    def watchdog(self) -> Iterator[None]:
        """Arm the timer for the time left; on exit cancel it, then close the duplicates."""

        timer = threading.Timer(max(self.remaining(), 0.0), self._fire)
        timer.daemon = True
        with self._lock:
            self._armed = True
        started = False
        try:
            timer.start()
            started = True
            yield
        finally:
            timer.cancel()
            with self._lock:
                self._armed = False
                watched, self._watched = self._watched, []
            for duplicate in watched:
                duplicate.close()
            if started:
                timer.join()


class _DeadlineRequest(urllib.request.Request):
    """A Request that carries its _Deadline to the handlers' ``do_open``."""

    def __init__(self, url: str, deadline: _Deadline, **kwargs: Any) -> None:
        super().__init__(url, **kwargs)
        self.deadline = deadline


class _DeadlineHandler(urllib.request.AbstractHTTPHandler):
    """``do_open`` with a connection that makes its socket through the request's
    _Deadline; a request without one is refused, never sent unbounded."""

    def do_open(self, http_class: Any, req: urllib.request.Request, **http_conn_args: Any) -> Any:
        if not isinstance(req, _DeadlineRequest):
            raise urllib.error.URLError("exchange_request_without_deadline")
        deadline = req.deadline

        def connection(host: str, **kwargs: Any) -> Any:
            made = http_class(host, **kwargs)
            made._create_connection = deadline.connect  # HTTPConnection.connect's socket hook
            return made

        return super().do_open(connection, req, **http_conn_args)


class _DeadlineHTTPHandler(_DeadlineHandler, urllib.request.HTTPHandler):
    pass


class _DeadlineHTTPSHandler(_DeadlineHandler, urllib.request.HTTPSHandler):
    pass


# No proxy entries: a system proxy must never see the token or the LAN traffic. The two
# deadline handlers replace urllib's stock http and https handlers.
_OPENER = urllib.request.build_opener(
    urllib.request.ProxyHandler({}),
    _RefuseRedirect(),
    _DeadlineHTTPHandler(),
    _DeadlineHTTPSHandler(),
)


def _scrub(text: str, token: str) -> str:
    cleaned = "".join(char if char.isprintable() else " " for char in text)
    if token:
        cleaned = cleaned.replace(token, "[redacted]")
    return cleaned[:MAX_DETAIL_CHARS]


def _cause(reason: Any) -> str:
    return type(reason).__name__ if isinstance(reason, BaseException) else "url_error"


def _timed_out() -> dict[str, Any]:
    return _refusal("exchange_timeout", f"limit_{TIMEOUT_SECONDS:g}_seconds")


def _read_body(response: Any, deadline: float, limit: int) -> bytes | None:
    """At most ``limit`` bytes of an http.client response, or None when it holds more.

    The body is read in ``read1`` calls, each made after the socket timeout is re-armed to
    the time left before ``deadline``, so a server trickling bytes raises TimeoutError once
    it is spent. One ``read1`` is one receive for a body with a Content-Length, but can be
    several for a chunked one (the chunk-size line, the data, its CRLF), each bounded by
    that re-armed timeout; the caller keeps the watchdog armed over the whole read
    (_send), which bounds the rest where its shutdown wakes a blocked read (POSIX).
    http.client drops ``fp`` once the body is complete; a response with no socket to
    re-arm is refused rather than read without a bound.
    """

    chunks: list[bytes] = []
    size = 0
    while True:
        reader = getattr(response, "fp", None)
        if reader is None:
            return b"".join(chunks)
        sock = getattr(getattr(reader, "raw", None), "_sock", None)
        if sock is None:
            raise http.client.HTTPException("response_without_socket")
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("exchange_deadline")
        sock.settimeout(remaining)
        chunk = response.read1(min(READ_CHUNK_BYTES, limit + 1 - size))
        if not chunk:
            return b"".join(chunks)
        chunks.append(chunk)
        size += len(chunk)
        if size > limit:
            return None


def _http_refusal(exc: urllib.error.HTTPError, token: str, deadline: float) -> dict[str, Any]:
    """``exchange_http_<code>`` with the server's own ``error: reason``, token scrubbed."""

    detail = ""
    with contextlib.suppress(OSError, ValueError, RecursionError, http.client.HTTPException):
        raw = _read_body(exc.fp, deadline, MAX_ERROR_BODY_BYTES) if exc.fp is not None else None
        payload = json.loads(raw.decode("utf-8")) if raw else None
        if isinstance(payload, dict):
            detail = ": ".join(
                payload[key] for key in ("error", "reason") if isinstance(payload.get(key), str)
            )
    return _refusal(f"exchange_http_{int(exc.code)}", _scrub(detail, token))


def _request(
    config: ExchangeConfig, method: str, path: str, payload: Any = None
) -> dict[str, Any]:
    """Send one request: ``{"ok": True, "body": <JSON>}`` or a named refusal.

    One attempt under one deadline, TIMEOUT_SECONDS from the start (_Deadline): each
    connect attempt gets the time left as its timeout, and from the moment a connection
    exists a watchdog shuts it down at the deadline. On POSIX that shutdown wakes the
    blocked read, so a server that stalls or trickles the TLS handshake, the status line,
    the headers or the body -- an error body included -- cannot hold the call past the
    deadline. On Windows it does not wake a read already blocked: that read ends at its
    socket timeout -- the time left at connect for every step before the body, the time
    left re-armed before each body read -- or when its next byte meets the shut-down
    socket, so there a call can run up to one connect-time timeout past the deadline. A
    request the watchdog cut answers ``exchange_timeout``, whatever the stack raised or
    read after the cut. Resolving a host name comes before any socket exists and only the
    system resolver bounds it; an IP address needs no lookup. No retry, no redirect, no
    proxy. Every call carries ``Authorization: Bearer <token>`` (unredirected) and
    ``Content-Type: application/json``.
    """

    deadline = _Deadline(TIMEOUT_SECONDS)
    data = None
    if payload is not None:
        try:
            data = _wire_bytes(payload)
        except (TypeError, ValueError, RecursionError) as exc:
            return _refusal("exchange_request_invalid", f"body_not_json:{type(exc).__name__}")
    request = _DeadlineRequest(config.url + API_PREFIX + path, deadline, data=data, method=method)
    request.add_unredirected_header("Authorization", f"Bearer {config.token}")
    request.add_header("Content-Type", "application/json")
    request.add_header("Accept", "application/json")
    remaining = deadline.remaining()
    if remaining <= 0:
        return _timed_out()
    reply = _send(request, config.token, deadline, remaining)
    return _timed_out() if deadline.cut else reply


def _send(
    request: _DeadlineRequest, token: str, deadline: _Deadline, remaining: float
) -> dict[str, Any]:
    """Open ``request`` and read the reply -- its JSON or, for a 4xx/5xx, the server's
    error body -- all while its watchdog is armed: the JSON or a named refusal. The
    watchdog is disarmed only once the reply or the error body is fully read or capped,
    and before this returns, so ``deadline.cut`` is final by then."""

    try:
        with deadline.watchdog():
            try:
                with _OPENER.open(request, timeout=remaining) as response:
                    raw = _read_body(response, deadline.at, MAX_RESPONSE_BYTES)
            except urllib.error.HTTPError as exc:
                # An HTTPError is a URLError: caught here, inside the watchdog, so its
                # error body is read under the same deadline as any reply.
                with exc:
                    return _http_refusal(exc, token, deadline.at)
    except urllib.error.URLError as exc:
        # urllib wraps a socket timeout raised during connect or the status-line read as
        # URLError(TimeoutError): when it beats the watchdog it is still a timeout.
        if isinstance(exc.reason, TimeoutError):
            return _timed_out()
        return _refusal("exchange_unreachable", _cause(exc.reason))
    except TimeoutError:
        return _timed_out()
    except OSError as exc:  # a reset after the connection was made
        return _refusal("exchange_unreachable", type(exc).__name__)
    except http.client.HTTPException as exc:
        return _refusal("exchange_protocol_error", type(exc).__name__)
    except ValueError as exc:
        return _refusal("exchange_request_invalid", type(exc).__name__)
    if raw is None:
        return _refusal("exchange_response_too_large", f"limit_{MAX_RESPONSE_BYTES}_bytes")
    try:
        return {"ok": True, "body": json.loads(raw.decode("utf-8"))}
    except RecursionError:
        return _refusal("exchange_reply_invalid", "json_too_deep")
    except ValueError:
        return _refusal("exchange_reply_invalid", "not_json")


# The once-per-process hello: (url, hub_id, label) keys, LRU-bounded, hits measured.
_HELLO_LOCK = threading.Lock()
_HELLO_SENT: OrderedDict[tuple[str, str, str], None] = OrderedDict()
_HELLO_STATS = {"hits": 0, "misses": 0}


def hello_cache_info() -> dict[str, int]:
    """The hello memo's measured hits, misses, entries and limit."""

    with _HELLO_LOCK:
        return {**_HELLO_STATS, "entries": len(_HELLO_SENT), "limit": HELLO_CACHE_LIMIT}


def _hello_body(config: ExchangeConfig) -> dict[str, Any]:
    return {"hub_id": config.hub_id, "label": config.label, "version": __version__}


def _say_hello(
    config: ExchangeConfig, hello: dict[str, Any], *, force: bool = False
) -> dict[str, Any] | None:
    """POST /hello once per process for this server, hub and label; None once said.

    ``force`` sends it regardless of the memo -- the server's last_seen only moves, and a
    restarted server only relearns the hub, when a hello arrives -- and records a
    success in the memo as the first hello does.
    """

    key = (config.url, config.hub_id, config.label)
    with _HELLO_LOCK:
        if not force and key in _HELLO_SENT:
            _HELLO_SENT.move_to_end(key)
            _HELLO_STATS["hits"] += 1
            return None
        _HELLO_STATS["misses"] += 1
    reply = _request(config, "POST", "/hello", hello)
    if not reply["ok"]:
        return reply
    with _HELLO_LOCK:
        _HELLO_SENT[key] = None
        _HELLO_SENT.move_to_end(key)
        while len(_HELLO_SENT) > HELLO_CACHE_LIMIT:
            _HELLO_SENT.popitem(last=False)
    return None


def _refused_status_field(reply: dict[str, Any]) -> bool:
    """True for exactly an older server's refusal of an unknown hello field."""

    return reply.get("error") == "exchange_http_400" and str(reply.get("detail", "")).startswith(
        "invalid_request"
    )


def _greet(
    root: Path,
    config: ExchangeConfig,
    *,
    force: bool = False,
    status: dict[str, int] | None = None,
) -> dict[str, Any] | None:
    """The hello behind the ``private_names`` guard: None once said, else the refusal.

    A private-name hit in the hello sends nothing (``private_name_refused``). ``status``
    (integer counts, see ``_hello_status``) rides along when it is not empty; a server
    that refuses it with HTTP 400 ``invalid_request`` gets one more hello without it,
    and any other refusal is returned as it is. The downgrade is not remembered.
    """

    hello = _hello_body(config)
    if status:
        hello["status"] = dict(status)
    hit = private_names.refusal(root, "exchange_hello", hello)
    if hit is not None:
        return _refusal("private_name_refused", hit)
    reply = _say_hello(config, hello, force=force)
    if reply is not None and status and _refused_status_field(reply):
        return _say_hello(config, _hello_body(config), force=force)
    return reply


def _problem_id(raw: Any) -> str | None:
    """``raw`` as an inbox-safe id: ``[A-Za-z0-9_-]{1,64}`` and no Windows device name."""

    if isinstance(raw, bool) or not isinstance(raw, (int, str)):
        return None
    text = str(raw)
    if PROBLEM_ID_RE.fullmatch(text) is None or text.lower() in _RESERVED_STEMS:
        return None
    return text


# -- operations --------------------------------------------------------------------------


def push_report(repo: str | os.PathLike[str], report: Any) -> dict[str, Any]:
    """Send one problem report: ``{ok: true, problem_id, merged}`` or a named refusal.

    The body gets this hub's hub_id, the signature and the package version. It and the
    hello pass ``private_names.refusal`` first: a hit returns ``private_name_refused``
    with the guard's ``table.column`` detail, and nothing is sent.
    """

    root = Path(repo)
    config = load_config(root)
    if not isinstance(config, ExchangeConfig):
        return config
    body, cause = _report_body(config.hub_id, report)
    if body is None:
        return _refusal("exchange_report_invalid", cause)
    hello = _hello_body(config)
    for table, values in (("exchange_report", body), ("exchange_hello", hello)):
        hit = private_names.refusal(root, table, values)
        if hit is not None:
            return _refusal("private_name_refused", hit)
    unsaid = _say_hello(config, hello)
    if unsaid is not None:
        return unsaid
    reply = _request(config, "POST", "/reports", body)
    if not reply["ok"]:
        return reply
    result = reply["body"]
    problem_id = _problem_id(result.get("problem_id")) if isinstance(result, dict) else None
    merged = result.get("merged") if isinstance(result, dict) else None
    if problem_id is None or not isinstance(merged, bool):
        return _refusal("exchange_reply_invalid", "report_reply_shape")
    # The server took it: remember it is ours, so its fix can come back (best effort).
    _update_ledger(
        root, REPORTED_NAME, {problem_id.casefold(): {"at": _utc_stamp()}}, MAX_LEDGER_ENTRIES
    )
    return {"ok": True, "problem_id": problem_id, "merged": merged}


def _inbox_files(
    root: Path, problems: list[Any]
) -> tuple[dict[str, bytes], int, dict[str, int]]:
    """Every pulled problem validated and encoded before any is written.

    Returns the inbox files (casefolded problem id -> bytes), how many of them carry a
    private-name hit, and the rejected count per reason: ``problem_not_an_object``,
    ``problem_id_invalid``, ``problem_id_case_collision`` (ids equal once casefolded would
    share one file on a case-insensitive file system, so none of them is written) and
    ``problem_unencodable`` (a lone surrogate, or nesting too deep to encode).
    """

    rejected: Counter[str] = Counter()
    by_name: dict[str, list[tuple[str, dict[str, Any]]]] = {}
    for problem in problems:
        if not isinstance(problem, dict):
            rejected["problem_not_an_object"] += 1
            continue
        problem_id = _problem_id(problem.get("id"))
        if problem_id is None:
            rejected["problem_id_invalid"] += 1
            continue
        by_name.setdefault(problem_id.casefold(), []).append((problem_id, problem))
    files: dict[str, bytes] = {}
    flagged = 0
    for name, group in by_name.items():
        if len(group) > 1:
            rejected["problem_id_case_collision"] += len(group)
            continue
        [(problem_id, problem)] = group
        hit = private_names.refusal(root, "exchange_problem", problem)
        row: dict[str, Any] = {
            "schema_id": INBOX_SCHEMA_ID,
            "problem_id": problem_id,
            "private_name_hit": hit is not None,
            "problem": problem,
        }
        if hit is not None:
            row["private_name_detail"] = hit
        try:
            files[name] = _json_bytes(row)
        except (UnicodeEncodeError, RecursionError):
            rejected["problem_unencodable"] += 1
            continue
        if hit is not None:
            flagged += 1
    return files, flagged, dict(sorted(rejected.items()))


def _write_inbox(directory: Path, files: Mapping[str, bytes]) -> dict[str, Any]:
    """Write each inbox file whose bytes changed: ``{"ok": True, "new": n}`` or a refusal."""

    new = 0
    for name in sorted(files):
        target = directory / f"{name}.json"
        data = files[name]
        try:
            existing = _read_capped(target, len(data))
            exists = True
        except FileNotFoundError:
            existing, exists = None, False
        except _NotAFile:
            return _refusal("exchange_inbox_unreadable", "not_a_file")
        except OSError as exc:
            return _refusal("exchange_inbox_unreadable", type(exc).__name__)
        if existing == data:
            continue
        try:
            _write_atomic(target, data)
        except OSError as exc:
            return _refusal("exchange_inbox_unwritable", type(exc).__name__)
        if not exists:
            new += 1
    return {"ok": True, "new": new}


def pull_problems(repo: str | os.PathLike[str], status: str = "new") -> dict[str, Any]:
    """Pull the server's problems into ``.aiworkhub/runtime/exchange/inbox/``.

    Replies counts only: ``{ok, pulled, new, flagged, rejected, rejected_reasons,
    truncated, inbox_dir}``, where ``truncated`` passes the server's own flag through: its
    list was cut. Every row is validated and encoded before any is written, and a rejected
    one is counted under its reason, so no row lands outside the inbox or under another
    row's name. A problem that names a private-names entry is written with
    ``private_name_hit: true``, never dropped. An unchanged row is not rewritten. The inbox
    must be a real directory inside the repository: ``exchange_inbox_unsafe`` otherwise.
    Only the developer hub (the AIWorkHub source repository) marks the problems it pulled
    as ``pulled`` on the server: a member that did would hide them from the one hub that
    can fix them.
    """

    root = Path(repo)
    config = load_config(root)
    if not isinstance(config, ExchangeConfig):
        return config
    wanted = status.strip() if isinstance(status, str) else None
    if wanted is None or (wanted and wanted not in PROBLEM_STATUSES):
        return _refusal(
            "exchange_status_invalid",
            "status must be empty or one of: " + ", ".join(PROBLEM_STATUSES),
        )
    return _pull(root, config, wanted, mark=_developer_hub(root))


def _pull(
    root: Path,
    config: ExchangeConfig,
    wanted: str,
    *,
    mark: bool,
    limit: int | None = None,
    keep: Callable[[Any], bool] | None = None,
) -> dict[str, Any]:
    """The pull behind ``pull_problems`` and a member's sync.

    ``keep`` drops rows before they are validated or written (a member keeps only its own
    fixed problems); ``mark`` reports the pulled ``new`` rows as ``pulled``.
    """

    unsaid = _greet(root, config)
    if unsaid is not None:
        return unsaid
    query = ([f"status={wanted}"] if wanted else []) + ([f"limit={limit}"] if limit else [])
    reply = _request(config, "GET", "/problems" + ("?" + "&".join(query) if query else ""))
    if not reply["ok"]:
        return reply
    body = reply["body"]
    problems = body.get("problems") if isinstance(body, dict) else None
    if not isinstance(problems, list):
        return _refusal("exchange_reply_invalid", "problems_not_a_list")
    truncated = body.get("truncated")
    if not isinstance(truncated, bool):
        return _refusal("exchange_reply_invalid", "truncated_not_a_bool")
    if keep is not None:
        problems = [problem for problem in problems if keep(problem)]
    files, flagged, rejected = _inbox_files(root, problems)
    new = 0
    if files:
        try:
            directory = _contained_dir(root, (*EXCHANGE_PARTS, INBOX_NAME))
        except OSError as exc:
            return _refusal("exchange_inbox_unwritable", type(exc).__name__)
        if directory is None:
            return _refusal(
                "exchange_inbox_unsafe",
                f"{INBOX_RELATIVE} must be a real directory inside the repository, "
                "not under a symlink or junction",
            )
        written = _write_inbox(directory, files)
        if not written["ok"]:
            return written
        new = written["new"]
    status_error = _mark_pulled(config, problems, files) if mark else None
    result: dict[str, Any] = {
        "ok": True,
        "pulled": len(files),
        "new": new,
        "flagged": flagged,
        "rejected": sum(rejected.values()),
        "rejected_reasons": rejected,
        "truncated": truncated,
        "inbox_dir": INBOX_RELATIVE,
    }
    if status_error is not None:
        # Only on failure, and by name: the reply stays counts only, and sync() copies it
        # into sync_status.json.
        result["status_error"] = status_error
    return result


def _sync_status(reply: Mapping[str, Any]) -> dict[str, Any]:
    """The sync_status.json body for one attempt: its outcome and, when it pulled, counts.

    ``error`` is the refusal's name alone, never its detail, and no field can hold the token.
    ``status_error`` appears only when marking pulled problems failed, again by name.
    """

    ok = reply.get("ok") is True
    error = None if ok else reply.get("error")
    body = {
        "ok": ok,
        "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "error": error if isinstance(error, str) else (None if ok else "exchange_sync_failed"),
        "pulled": reply.get("pulled", 0) if ok else 0,
        "new": reply.get("new", 0) if ok else 0,
    }
    if ok and isinstance(reply.get("status_error"), str):
        body["status_error"] = reply["status_error"]
    return body


def _write_sync_status(root: Path, status: Mapping[str, Any]) -> None:
    """Persist ``status`` to sync_status.json, owner-only, inside the checked exchange
    directory. Best effort by design: a status that cannot be written (an unsafe
    directory, a refused ACL, an I/O error) is dropped and the attempt's own reply still
    reports the outcome."""

    try:
        directory = _contained_dir(root, EXCHANGE_PARTS)
        if directory is None:
            return
        _write_atomic(directory / SYNC_STATUS_NAME, _json_bytes(status), owner_only=True)
    except (OSError, _AclRefused, UnicodeEncodeError, RecursionError):
        return


def _hello_status(root: Path) -> dict[str, int]:
    """The integer counts a periodic hello carries; a count that cannot be read is left out.

    Each count is one bounded read-only query against THIS repository, imported lazily so
    importing this module stays cheap. Integers only: no title, name, path or text can
    leave the hub through here. Never raises; ``{}`` means nothing could be read and no
    ``status`` is sent. ``workers_running`` has no cheap reader yet, so it is not sent.
    """

    counts: dict[str, int] = {}
    with contextlib.suppress(Exception):
        from . import dashboard

        cards = dashboard.exact_status_counts(root)
        for status in ("pending", "processing", "review"):
            counts[f"cards_{status}"] = int(cards[status])
    with contextlib.suppress(Exception):
        from . import dashboard, needfix_store

        # The store opener creates a missing database; a count must never write one.
        if needfix_store._db_path(root).is_file():
            total = needfix_store.count_needfix(root)
            closed = sorted(dashboard._NEEDFIX_CLOSED_STATUSES - {"archived"})
            counts["needfix_open"] = max(
                0, total - sum(needfix_store.count_needfix(root, status=s) for s in closed)
            )
    with contextlib.suppress(Exception):
        from . import roadmap_store

        if roadmap_store._db_path(root).is_file():
            by_status = roadmap_store.count_items_by_status(root)
            counts["roadmap_open"] = sum(
                int(n) for name, n in by_status.items() if name != "completed"
            )
    return {key: value for key, value in counts.items() if isinstance(value, int) and value >= 0}


def _developer_hub(root: Path) -> bool:
    """True when ``root`` is the AIWorkHub source repository: the one hub that can fix
    AIWorkHub. Any other repository is a member. Never raises; unknown is a member."""

    try:
        from .agent_tool_instructions import aiworkhub_source_repo

        return aiworkhub_source_repo(root) is True
    except Exception:
        return False


def _version_tuple(text: Any) -> tuple[int, int, int] | None:
    """(major, minor, patch) of an exact X.Y.Z string, else None (never guessed)."""

    if not isinstance(text, str) or _SEMVER_RE.fullmatch(text) is None:
        return None
    major, minor, patch = (int(part) for part in text.split("."))
    return major, minor, patch


def _utc_stamp() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def _member_pull(root: Path, config: ExchangeConfig) -> dict[str, Any]:
    """A member's sync pull: the problems THIS hub reported (reported.json) that the server
    marks fixed in a version this package already runs, minus those confirmed here.

    With nothing reported it asks nothing (only the hello was sent). It never posts a status.
    """

    reported = _ledger_ids(root, REPORTED_NAME)
    if not reported:
        return {
            "ok": True,
            "pulled": 0,
            "new": 0,
            "flagged": 0,
            "rejected": 0,
            "rejected_reasons": {},
            "truncated": False,
            "inbox_dir": INBOX_RELATIVE,
        }
    handled = _ledger_ids(root, HANDLED_NAME)
    running = _version_tuple(__version__)

    def keep(problem: Any) -> bool:
        if not isinstance(problem, dict):
            return False
        problem_id = _problem_id(problem.get("id"))
        fixed_in = _version_tuple(problem.get("fixed_in_version"))
        return (
            problem_id is not None
            and problem_id.casefold() in reported
            and problem_id.casefold() not in handled
            and fixed_in is not None
            and running is not None
            and fixed_in <= running
        )

    return _pull(root, config, "fixed", mark=False, limit=FIXED_QUERY_LIMIT, keep=keep)


def _developer_counts(root: Path) -> dict[str, int]:
    """The developer pass's ``{imported, fixed}`` counts; zeros when it could not run."""

    counts = {"imported": 0, "fixed": 0}
    try:
        from . import exchange_loop

        done = exchange_loop.developer_pass(root)
        for name in counts:
            value = done.get(name)
            if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
                counts[name] = value
    except Exception:  # best effort by design: sync's own reply stands
        return {"imported": 0, "fixed": 0}
    return counts


def say_hello(repo: str | os.PathLike[str]) -> dict[str, Any]:
    """One hello with this hub's current counts and nothing else: ``{ok: true}`` or the
    refusal. Same guard as ``sync``; it pulls nothing and writes no ``sync_status.json``."""

    root = Path(repo)
    config = load_config(root)
    if not isinstance(config, ExchangeConfig):
        return config
    return _greet(root, config, force=True, status=_hello_status(root)) or {"ok": True}


def sync(repo: str | os.PathLike[str]) -> dict[str, Any]:
    """Make this hub visible on the exchange server and move its problems.

    Exchange off (no client.json, empty url): ``exchange_disabled``, no socket and no
    status file. Otherwise the hello passes ``private_names.refusal`` as push_report's
    does (a hit sends nothing: ``private_name_refused``), is sent even when this process
    said one before -- it moves the server's last_seen, and a restarted server with an
    empty database learns the hub again -- and is followed by the role's pull. The
    developer hub (the AIWorkHub source repository) pulls ``new`` problems, marks them
    ``pulled`` and runs ``exchange_loop.developer_pass`` (reply gains ``imported`` and
    ``fixed`` counts). A member pulls only its own reported problems that are fixed in a
    version it runs and never posts a status. The outcome is written to
    ``sync_status.json`` = ``{ok, at, error, pulled, new}``; the token never is. Returns
    the pull's reply or the refusal.
    """

    root = Path(repo)
    config = load_config(root)
    if not isinstance(config, ExchangeConfig):
        if config.get("error") != "exchange_disabled":
            _write_sync_status(root, _sync_status(config))
        return config
    refused = _greet(root, config, force=True, status=_hello_status(root))
    if refused is not None:
        reply = refused
    elif _developer_hub(root):
        reply = pull_problems(root, "new")
        if reply.get("ok") is True:
            reply = {**reply, **_developer_counts(root)}
    else:
        reply = _member_pull(root, config)
    _write_sync_status(root, _sync_status(reply))
    return reply


def _read_ledger(directory: Path, name: str) -> dict[str, Any] | None:
    """One ledger file's rows, ``{}`` when absent or unusable content; None when unreadable.

    None (a link, a directory, an I/O error) tells the writer to leave the file alone; a
    file that is oversized, not UTF-8 JSON or not an object holds nothing recoverable and
    reads as empty, so the next write replaces it.
    """

    try:
        raw = _read_capped(directory / name, MAX_LEDGER_BYTES)
    except FileNotFoundError:
        return {}
    except (_NotAFile, OSError):
        return None
    if raw is None:
        return {}
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, RecursionError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _ledger_rows(root: Path, name: str) -> dict[str, Any]:
    """The rows of ledger ``name`` in this repository; empty when it is unusable."""

    try:
        directory = _contained_dir(root, EXCHANGE_PARTS, create=False)
    except OSError:
        return {}
    if directory is None:
        return {}
    return _read_ledger(directory, name) or {}


def _ledger_ids(root: Path, name: str, *, key: str | None = None) -> set[str]:
    """The casefolded ids of ledger ``name``; with ``key`` only the rows that carry a truthy
    ``key`` (imported.json: those with a NeedFix). Empty when the ledger is unusable."""

    return {
        row_id.casefold()
        for row_id, row in _ledger_rows(root, name).items()
        if key is None or (isinstance(row, dict) and row.get(key))
    }


def _update_ledger(root: Path, name: str, rows: Mapping[str, Any], cap: int) -> bool:
    """Replace the given rows of ledger ``name`` and write it atomically; True when written.

    Best effort by design: the server already took what the row records, so a ledger that
    cannot be written (an unsafe directory, an I/O error, an unencodable value) is dropped
    and the caller's own reply stands. Past ``cap`` rows the oldest ``at`` goes first.
    """

    try:
        with _LEDGER_LOCK:
            directory = _contained_dir(root, EXCHANGE_PARTS)
            if directory is None:
                return False
            ledger = _read_ledger(directory, name)
            if ledger is None:
                return False
            ledger.update(rows)
            while len(ledger) > cap:
                oldest = min(
                    ledger,
                    key=lambda key: str(ledger[key].get("at", "")) if isinstance(ledger[key], dict) else "",
                )
                del ledger[oldest]
            _write_atomic(directory / name, _json_bytes(ledger))
    except (OSError, _AclRefused, UnicodeEncodeError, RecursionError, ValueError, TypeError):
        return False
    return True


def confirm_fix(repo: str | os.PathLike[str], problem_id: Any, verdict: str) -> dict[str, Any]:
    """Post one fix verdict for this hub and package version.

    ``verdict`` is confirmed_fixed, still_present or not_observed; the reply is
    ``{ok, problem_id, verdict, version}`` or a named refusal. Only after the server took
    the verdict is the casefolded id recorded in ``handled.json`` (``inbox_summary`` stops
    listing it); a refusal records nothing and a ledger write failure never fails the reply.
    """

    root = Path(repo)
    config = load_config(root)
    if not isinstance(config, ExchangeConfig):
        return config
    if verdict not in VERDICTS:
        return _refusal("exchange_verdict_invalid", "verdict must be one of: " + ", ".join(VERDICTS))
    target = _problem_id(problem_id.strip() if isinstance(problem_id, str) else problem_id)
    if target is None:
        return _refusal("exchange_problem_id_invalid", "problem_id must match [A-Za-z0-9_-]{1,64}")
    payload = {"hub_id": config.hub_id, "version": __version__, "verdict": verdict}
    reply = _request(config, "POST", f"/problems/{target}/confirmations", payload)
    if not reply["ok"]:
        return reply
    _update_ledger(
        root,
        HANDLED_NAME,
        {target.casefold(): {"verdict": verdict, "version": __version__, "at": _utc_stamp()}},
        MAX_HANDLED_ENTRIES,
    )
    return {"ok": True, "problem_id": target, "verdict": verdict, "version": __version__}


def exchange_problem_id_of(item: Any) -> str | None:
    """The exchange problem id a NeedFix row records in its provenance, else None.

    ``item`` is the row (a mapping with ``provenance``) or the provenance itself; the id
    must be a string that passes ``_problem_id``. This is the one reader of
    ``EXCHANGE_PROBLEM_KEY``.
    """

    if not isinstance(item, Mapping):
        return None
    provenance = item.get("provenance", item)
    raw = provenance.get(EXCHANGE_PROBLEM_KEY) if isinstance(provenance, Mapping) else None
    return _problem_id(raw) if isinstance(raw, str) else None


def _post_status(
    config: ExchangeConfig, problem_id: str, status: str, fixed_in_version: str | None = None
) -> dict[str, Any]:
    """POST /problems/<id>/status with ``{"status": status}`` (no hello), plus
    ``fixed_in_version`` only when one is given (the server accepts it with ``fixed``)."""

    payload = {"status": status}
    if fixed_in_version is not None:
        payload["fixed_in_version"] = fixed_in_version
    return _request(config, "POST", f"/problems/{problem_id}/status", payload)


def _record_status_error(root: Path, error: Any) -> None:
    """Put the name of a failed status report into sync_status.json, beside the last sync
    outcome (which is kept). Best effort by design: an unsafe directory or an I/O error
    drops it. Holds the refusal's name alone, never its detail, and never the token."""

    name = error if isinstance(error, str) and error else "exchange_status_failed"
    try:
        directory = _contained_dir(root, EXCHANGE_PARTS)
        if directory is None:
            return
        existing: dict[str, Any] = {}
        try:
            raw = _read_capped(directory / SYNC_STATUS_NAME, MAX_CONFIG_BYTES)
            data = json.loads(raw.decode("utf-8")) if raw is not None else None
            if isinstance(data, dict):
                existing = data
        except FileNotFoundError:
            pass
        except (_NotAFile, OSError):
            return
        except (RecursionError, ValueError):
            pass
        existing["status_error"] = name
        existing["status_error_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        _write_atomic(directory / SYNC_STATUS_NAME, _json_bytes(existing), owner_only=True)
    except (OSError, _AclRefused, UnicodeEncodeError, RecursionError):
        return


def report_status(repo: str | os.PathLike[str], problem_id: Any, status: str) -> dict[str, Any]:
    """Tell the server this problem is ``pulled``, ``converted`` or ``rejected`` here.

    Best effort and never raises: the reply is ``{ok, problem_id, status}`` or a named
    refusal. Exchange off (no client.json, an empty url) is ``exchange_disabled`` with no
    socket and no file written. Any other failure -- an unreachable hub, a timeout, a
    server refusal -- is also written, by name, to ``sync_status.json``.
    """

    root = Path(repo)
    try:
        config = load_config(root)
        if not isinstance(config, ExchangeConfig):
            return config
        if status not in REPORTABLE_STATUSES:
            return _refusal(
                "exchange_status_invalid", "status must be one of: " + ", ".join(REPORTABLE_STATUSES)
            )
        target = _problem_id(problem_id.strip() if isinstance(problem_id, str) else problem_id)
        if target is None:
            return _refusal("exchange_problem_id_invalid", "problem_id must match [A-Za-z0-9_-]{1,64}")
        reply = _post_status(config, target, status)
        if reply["ok"]:
            return {"ok": True, "problem_id": target, "status": status}
    except Exception as exc:  # best effort by design: the caller's own work already happened
        reply = _refusal("exchange_status_failed", type(exc).__name__)
    _record_status_error(root, reply.get("error"))
    return reply


def _mark_pulled(config: ExchangeConfig, problems: list[Any], files: Mapping[str, bytes]) -> str | None:
    """Report ``pulled`` for each problem this pull saw as ``new`` and wrote to the inbox.

    Never raises. Returns the name of the first failure, else None. A transport failure
    (unreachable, timeout) ends the loop, so a dead hub costs one deadline, not one per row.
    """

    first_error: str | None = None
    for problem in problems:
        if not isinstance(problem, dict) or problem.get("status") != "new":
            continue
        problem_id = _problem_id(problem.get("id"))
        if problem_id is None or problem_id.casefold() not in files:
            continue
        try:
            reply = _post_status(config, problem_id, "pulled")
        except Exception as exc:  # best effort by design
            reply = _refusal("exchange_status_failed", type(exc).__name__)
        if reply["ok"]:
            continue
        error = reply.get("error")
        name = error if isinstance(error, str) and error else "exchange_status_failed"
        first_error = first_error or name
        if name in TRANSPORT_ERRORS:
            break
    return first_error


def _inbox_entry(path: Path, stem: str) -> dict[str, Any] | None:
    """One inbox file as a summary item, or None when it is unreadable, oversized or corrupt."""

    try:
        raw = _read_capped(path, MAX_INBOX_FILE_BYTES)
    except (_NotAFile, OSError):
        return None
    if raw is None:
        return None
    try:
        row = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, RecursionError, ValueError):
        return None
    if not isinstance(row, dict):
        return None
    problem_id = _problem_id(row.get("problem_id"))
    if problem_id is None or problem_id.casefold() != stem:
        return None
    problem = row.get("problem")
    fields = problem if isinstance(problem, dict) else {}
    title = fields.get("title")
    status = fields.get("status")
    fixed_in = fields.get("fixed_in_version")
    return {
        "problem_id": problem_id,
        "title": title if isinstance(title, str) else None,
        "status": status if isinstance(status, str) else None,
        "fixed_in_version": fixed_in if isinstance(fixed_in, str) else None,
        "private_name_hit": row.get("private_name_hit") is True,
    }


def _sync_summary(root: Path) -> dict[str, Any] | None:
    """The last sync's ``{ok, at, error, pulled, new}`` from sync_status.json, else None."""

    try:
        directory = _contained_dir(root, EXCHANGE_PARTS, create=False)
        if directory is None:
            return None
        raw = _read_capped(directory / SYNC_STATUS_NAME, MAX_CONFIG_BYTES)
        data = json.loads(raw.decode("utf-8")) if raw is not None else None
    except (_NotAFile, OSError, UnicodeDecodeError, RecursionError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    summary = {name: data.get(name) for name in ("ok", "at", "error", "pulled", "new")}
    if isinstance(data.get("status_error"), str):
        summary["status_error"] = data["status_error"]
    return summary


def inbox_summary(repo: str | os.PathLike[str], limit: int = 5) -> dict[str, Any] | None:
    """What the manager should see of the exchange inbox, or None when there is nothing.

    None: Exchange is off (no client.json, an empty url, or any config refusal), the inbox
    is absent or unsafe, or every inbox id is in ``handled.json`` or has a NeedFix in
    ``imported.json``. Otherwise ``{count, skipped, items, sync, confirm_call}``: ``count``
    is the inbox files whose casefolded stem is neither, taken from the directory listing
    without reading a body; ``items`` reads only the newest ``limit`` of them through the
    capped reader, each ``{problem_id, title, status, fixed_in_version, private_name_hit}``
    (a member sees "fixed in X, check and confirm"); a file that is unreadable, oversized
    or corrupt is left out and counted in ``skipped``. Never raises.
    """

    root = Path(repo)
    if not isinstance(load_config(root), ExchangeConfig):
        return None
    handled = _ledger_ids(root, HANDLED_NAME) | _ledger_ids(root, IMPORTED_NAME, key="needfix_id")
    try:
        directory = _contained_dir(root, (*EXCHANGE_PARTS, INBOX_NAME), create=False)
        if directory is None:
            return None
        found: list[tuple[int, str, Path]] = []
        with os.scandir(directory) as entries:
            for entry in entries:
                stem, extension = os.path.splitext(entry.name)
                if extension != ".json" or PROBLEM_ID_RE.fullmatch(stem) is None:
                    continue
                if stem.casefold() in handled:
                    continue
                try:
                    stamp = entry.stat(follow_symlinks=False).st_mtime_ns
                except OSError:
                    stamp = 0
                found.append((stamp, stem.casefold(), Path(entry.path)))
    except OSError:
        return None
    if not found:
        return None
    found.sort(key=lambda item: (item[0], item[1]), reverse=True)
    wanted = limit if isinstance(limit, int) and not isinstance(limit, bool) else 5
    items: list[dict[str, Any]] = []
    skipped = 0
    for _, stem, path in found[: max(0, wanted)]:
        entry_summary = _inbox_entry(path, stem)
        if entry_summary is None:
            skipped += 1
        else:
            items.append(entry_summary)
    return {
        "count": len(found),
        "skipped": skipped,
        "items": items,
        "sync": _sync_summary(root),
        "confirm_call": {
            "tool": CONFIRM_TOOL,
            "arguments": {"problem_id": "<problem_id>", "verdict": "|".join(VERDICTS)},
        },
    }
