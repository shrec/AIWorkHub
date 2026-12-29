"""NF-2026-02841: the exchange client against the REAL exchange server, in-process.

exchange_server/aiworkhub_exchange.py is loaded by tests/test_exchange_server.py's own
loader (one module name, so one copy per process) and served on 127.0.0.1 port 0 from a
thread, with a temp data directory and a known token. The hostile-problem-id and
row-validation cases replace the client's one transport helper, because the real server
only emits integer ids; the deadline, deep-JSON and truncated cases talk to a scripted
stdlib HTTP server, because the real one never misbehaves that way.
"""

from __future__ import annotations

import ast
import getpass
import hashlib
import http.server
import json
import logging
import os
import secrets
import socket
import stat
import subprocess
import sys
import threading
import time
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import pytest

from aiworkhub import __version__, exchange_client, private_names

REPO_ROOT = Path(__file__).resolve().parents[1]
CLIENT_PATH = REPO_ROOT / "src" / "aiworkhub" / "exchange_client.py"
# The one table of URL and token cases; the VS Code extension's test asserts it too.
FIXTURE_PATH = Path(__file__).resolve().parent / "fixtures" / "exchange_url_cases.json"
PRIVATE_NAME = "Zebracorp"
OFF = {"ok": False, "error": "exchange_disabled"}
INBOX_RELATIVE = ".aiworkhub/runtime/exchange/inbox"
HUB_ID = "0123456789abcdef"
# A round trip to a local test server measures the client, not the host: once a saturated
# host CPU alone ran one push past the 5 s production deadline. The live and fake fixtures
# therefore give each request this long, through the TIMEOUT_SECONDS that _request reads
# on every call. test_api_vocabulary_matches_the_server still pins the 5 s default, and
# each deadline test sets its own short limit after the fixture's.
LOCAL_ROUND_TRIP_TIMEOUT_SECONDS = 60.0


@pytest.fixture(scope="module")
def exchange() -> Any:
    """The real exchange server module, loaded by tests/test_exchange_server.py's own loader
    under its one module name; a checkout without it fails these tests, never skips."""

    from test_exchange_server import _load_module

    return _load_module()


@dataclass
class Live:
    url: str
    token: str
    store: Any


@pytest.fixture
def live(tmp_path: Path, exchange: Any, monkeypatch: pytest.MonkeyPatch) -> Iterator[Live]:
    monkeypatch.setattr(exchange_client, "TIMEOUT_SECONDS", LOCAL_ROUND_TRIP_TIMEOUT_SECONDS)
    token = "nf02841-" + secrets.token_hex(16)
    server = exchange.build_server("127.0.0.1", 0, tmp_path / "exchange-data", token)
    thread = threading.Thread(
        target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True
    )
    thread.start()
    try:
        host, port = server.server_address[:2]
        yield Live(f"http://{host}:{port}", token, server.store)
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def _new_repo(tmp_path: Path, name: str) -> Path:
    root = tmp_path / name
    root.mkdir()
    return root


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    return _new_repo(tmp_path, "repo")


@pytest.fixture
def no_socket(monkeypatch: pytest.MonkeyPatch) -> list:
    """Record every socket.create_connection call and fail it."""

    calls: list = []

    def refuse(*args: Any, **kwargs: Any) -> Any:
        calls.append(args[:1])
        raise AssertionError("the exchange client opened a socket")

    monkeypatch.setattr(socket, "create_connection", refuse)
    return calls


def _configure(root: Path, url: str, token: str, **extra: Any) -> Path:
    path = exchange_client.config_path(root)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"url": url, "label": "", "token": token, **extra}), encoding="utf-8")
    return path


def _fresh_hub_id() -> str:
    """A hub_id the test seeds, new each time. The hello memo is process-wide and keyed on
    (url, hub_id, label): a reused ephemeral port plus a shared hub_id would skip the hello
    and leave the server without the hub."""

    return secrets.token_hex(8)


def _deny(root: Path, name: str = PRIVATE_NAME) -> None:
    path = private_names.list_path(root)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"names": [{"name": name}]}), encoding="utf-8")


def _report(**overrides: Any) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "title": "worker validation timed out",
        "tool": "tool-x",
        "kind": "timeout",
        "severity": "high",
        "conditions": {"os": "linux", "attempts": 3},
        "measured": {
            "occurrences": 2,
            "window_seconds": 3600,
            "lost_seconds": 12.5,
            "lost_tokens": 400,
        },
    }
    payload.update(overrides)
    return payload


def _unmeasured(**overrides: Any) -> dict[str, Any]:
    payload = _report(**overrides)
    del payload["measured"]
    return payload


def _all_operations(root: Path) -> list[dict[str, Any]]:
    return [
        exchange_client.push_report(root, _report()),
        exchange_client.pull_problems(root),
        exchange_client.confirm_fix(root, "1", "confirmed_fixed"),
    ]


def _inbox_state(inbox: Path) -> dict[str, tuple[int, bytes]]:
    return {path.name: (path.stat().st_mtime_ns, path.read_bytes()) for path in inbox.iterdir()}


def _assert_owner_only(path: Path) -> None:
    """``path`` grants its owner alone: mode 0o600 on POSIX; on Windows, as icacls lists it,
    no inherited ACE and every ACE for the current user."""

    if sys.platform != "win32":
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
        return
    listed = subprocess.run(
        [exchange_client._icacls_program(), path.name],
        cwd=path.parent,
        capture_output=True,
        text=True,
        errors="replace",
        timeout=30,
        check=True,
    ).stdout
    aces = [line.strip() for line in listed.replace(path.name, "", 1).splitlines() if ":(" in line]
    assert aces and "(I)" not in listed, listed
    user = getpass.getuser().casefold()
    principals = {ace.split(":(", 1)[0].casefold() for ace in aces}
    assert all(name == user or name.endswith("\\" + user) for name in principals), listed


# NF-2026-02558 measured it first for key files: inside the AppContainer validation lane
# the token cannot open a freshly created file for WRITE_DAC. There icacls exits 5
# (ERROR_ACCESS_DENIED) on client.json's temp file, so the client fails closed with
# exchange_client_acl_failed whenever it would write client.json -- as production must.
# Only the test whose subject is that owner-only write-back skips there, keyed on this
# one measured cause; every other test seeds its hub_id and runs everywhere.
OWNER_ONLY_LANE_CAUSE = "icacls_exit_5"
OWNER_ONLY_LANE_SKIP_REASON = (
    "NF-2026-02841 (as NF-2026-02558): icacls cannot make client.json owner-only inside "
    "the AppContainer validation lane, which denies WRITE_DAC on a new file "
    "(icacls_exit_5); production fails closed there and host/CI run this test"
)


@pytest.fixture
def owner_only_acl_blocked(tmp_path: Path) -> bool:
    """Perform the client's own owner-only write of client.json beside the test's repo.

    The probe is exchange_client._write_config -- the very call that persists a generated
    hub_id -- on ``tmp_path/acl-probe``: _contained_dir creates its
    .aiworkhub/runtime/exchange as the test's own repository gets one, and _write_atomic
    runs icacls on the O_EXCL temp file while its descriptor is still open. A probe on a
    closed file elsewhere in basetemp once passed where this write then failed. Blocked
    only when the write is refused with exactly OWNER_ONLY_LANE_CAUSE; every other outcome
    -- success, another cause, a host without the ACL step, any exception -- is not
    blocked: the probe fails open to running the test. Its argument is that it performs
    the same write, so a pass on a host says nothing about the lane.
    """

    if not exchange_client._OWNER_ONLY_BY_ACL:
        return False
    probe = tmp_path / "acl-probe"
    try:
        probe.mkdir()
        reply = exchange_client._write_config(probe, {"url": "", "token": "", "hub_id": HUB_ID})
    except Exception:  # noqa: BLE001 - an unknown result never skips
        return False
    return reply == {
        "ok": False,
        "error": "exchange_client_acl_failed",
        "detail": OWNER_ONLY_LANE_CAUSE,
    }


def _link_dir(link: Path, target: Path) -> None:
    """Make ``link`` a directory link to ``target``: a junction on Windows, which needs no
    privilege, a symlink elsewhere; skips with the sandbox_capability_denied cause."""

    target.mkdir(parents=True, exist_ok=True)
    link.parent.mkdir(parents=True, exist_ok=True)
    try:
        if sys.platform == "win32":
            import _winapi

            _winapi.CreateJunction(str(target), str(link))
        else:
            link.symlink_to(target, target_is_directory=True)
    except OSError as exc:
        pytest.skip(f"sandbox_capability_denied:symlink:{type(exc).__name__}")


# --------------------------------------------------------------------------- module


def test_module_is_stdlib_only() -> None:
    tree = ast.parse(CLIENT_PATH.read_text(encoding="utf-8"))
    absolute: set[str] = set()
    relative: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            absolute.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            if node.level:
                relative.update([node.module] if node.module else [a.name for a in node.names])
            else:
                absolute.add(node.module or "")
    roots = {name.split(".")[0] for name in absolute} - {"__future__"}
    assert roots and roots <= set(sys.stdlib_module_names), roots - set(sys.stdlib_module_names)
    # subprocess runs only System32's icacls, on Windows, to make client.json owner-only;
    # ctypes reads the process token's account for that grant (GetUserNameW); socket makes
    # the request deadline's connections and lets its watchdog cut them.
    assert not roots & {"multiprocessing", "ssl", "logging"}
    # Inside the package it needs only the private-names guard, the version and the
    # sanctioned platform facade (is_windows, headless subprocess flags), plus the three
    # stores whose counts the periodic hello carries, the role predicate and the developer
    # hub's loop, all imported lazily inside their one function so that importing this
    # module stays cheap.
    assert relative == {
        "private_names",
        "_version",
        "platform_io",
        "dashboard",
        "needfix_store",
        "roadmap_store",
        "agent_tool_instructions",
        "exchange_loop",
    }
    module_level = {
        node.module or alias.name
        for node in tree.body
        if isinstance(node, ast.ImportFrom) and node.level
        for alias in node.names
    }
    assert not module_level & {"dashboard", "needfix_store", "roadmap_store"}


def test_api_vocabulary_matches_the_server(exchange: Any) -> None:
    assert exchange_client.PROBLEM_STATUSES == exchange.PROBLEM_STATUSES
    assert exchange_client.VERDICTS == exchange.VERDICTS
    assert exchange_client.REPORT_FIELDS == exchange.REPORT_FIELDS
    assert exchange_client.HUB_ID_RE.pattern == exchange.HUB_ID_RE.pattern
    assert exchange_client.TOKEN_RE.pattern == exchange.TOKEN_RE.pattern
    assert exchange_client.MAX_LABEL_CHARS == exchange.MAX_LABEL_CHARS
    assert exchange_client.TIMEOUT_SECONDS == 5.0
    assert exchange_client.MAX_RESPONSE_BYTES == 1024 * 1024


def test_client_file_vocabulary_matches_the_shared_fixture() -> None:
    """tests/fixtures/exchange_url_cases.json records the client file's vocabulary once;
    exchange-settings-nf02841.test.js asserts the VS Code extension's restated constants
    equal the same record, so the two writers of client.json cannot drift apart."""

    vocabulary = json.loads(FIXTURE_PATH.read_text(encoding="utf-8"))["client_file"]
    assert list(exchange_client.EXCHANGE_PARTS) == vocabulary["dir_parts"]
    assert exchange_client.CONFIG_NAME == vocabulary["name"]
    assert exchange_client.MAX_CONFIG_BYTES == vocabulary["max_bytes"]
    assert exchange_client.FILE_MODE == vocabulary["file_mode"] == 0o600
    assert exchange_client.ACL_TIMEOUT_SECONDS == vocabulary["acl_timeout_seconds"]
    assert exchange_client.SHARED_KEY == vocabulary["shared_key"] == "shared"
    assert list(exchange_client.MACHINE_PARTS) == vocabulary["machine_dir_parts"]
    assert vocabulary["machine_dir_parts"] == [".aiworkhub", "exchange"]


def test_url_and_token_rules_answer_the_shared_fixture() -> None:
    """tests/fixtures/exchange_url_cases.json is the one table of cases: the VS Code
    extension's predicates answer the same rows in exchange-settings-nf02841.test.js. A
    token row may carry ``repeat``: its token is the text repeated that many times."""

    cases = json.loads(FIXTURE_PATH.read_text(encoding="utf-8"))["cases"]
    urls = [case for case in cases if "url" in case]
    tokens = [
        (case["token"] * case.get("repeat", 1), case["valid"]) for case in cases if "token" in case
    ]
    assert urls and tokens and len(urls) + len(tokens) == len(cases)
    assert all(isinstance(case["valid"], bool) for case in cases)
    for case in urls:
        assert (exchange_client._base_url(case["url"]) is not None) is case["valid"], case
    for token, valid in tokens:
        assert exchange_client._token_ok(token) is valid, len(token)
    # The table covers what each rule turns on.
    refused = [case["url"] for case in urls if not case["valid"]]
    assert any(url.endswith("?") for url in refused) and any(url.endswith("#") for url in refused)
    assert any("@" in url for url in refused)
    assert any(not url.lower().startswith("http") for url in refused)
    assert any(urlsplit(case["url"]).path.strip("/") for case in urls if case["valid"])
    lengths = {(len(token), valid) for token, valid in tokens}
    assert {(15, False), (16, True), (4096, True), (4097, False)} <= lengths


# --------------------------------------------------------------------------- off and refusals


def test_missing_config_or_empty_url_is_off_and_opens_no_socket(
    repo: Path, no_socket: list
) -> None:
    assert _all_operations(repo) == [OFF] * 3
    assert not (repo / ".aiworkhub").exists(), "OFF writes nothing"
    for url in ("", "   "):
        path = _configure(repo, url, "t" * 32)
        before = path.read_bytes()
        assert _all_operations(repo) == [OFF] * 3
        assert path.read_bytes() == before, "no hub_id is generated while OFF"
    assert not exchange_client.inbox_dir(repo).exists()
    assert no_socket == []


def test_malformed_config_refuses_by_name_before_any_socket(repo: Path, no_socket: list) -> None:
    token = "t" * 32
    cases = [
        ({"url": "ftp://exchange-host/", "token": token}, "exchange_url_invalid"),
        ({"url": "http://user:pw@exchange-host/", "token": token}, "exchange_url_invalid"),
        ({"url": "http://exchange-host/?token=x", "token": token}, "exchange_url_invalid"),
        # An empty query or fragment refuses too: a "?" or "#" anywhere.
        ({"url": "http://exchange-host:8765/?", "token": token}, "exchange_url_invalid"),
        ({"url": "http://exchange-host:8765#", "token": token}, "exchange_url_invalid"),
        ({"url": "http://exchange-host:99999", "token": token}, "exchange_url_invalid"),
        ({"url": "http://exchange-host"}, "exchange_token_missing"),
        ({"url": "http://exchange-host", "token": "short"}, "exchange_token_invalid"),
        ({"url": "http://exchange-host", "token": token, "hub_id": "../x"}, "exchange_client_config_invalid"),
        ({"url": "http://exchange-host", "token": token, "label": "x" * 201}, "exchange_client_config_invalid"),
        ({"url": 5, "token": token}, "exchange_client_config_invalid"),
    ]
    path = exchange_client.config_path(repo)
    path.parent.mkdir(parents=True)
    for config, error in cases:
        path.write_text(json.dumps(config), encoding="utf-8")
        for reply in _all_operations(repo):
            assert reply["ok"] is False and reply["error"] == error, (config, reply)
            assert token not in json.dumps(reply)
    for raw in ("{not json", "[]"):
        path.write_text(raw, encoding="utf-8")
        errors = {reply["error"] for reply in _all_operations(repo)}
        assert errors == {"exchange_client_config_invalid"}
    assert no_socket == []


def test_client_json_nested_too_deep_is_refused_by_name(
    repo: Path, no_socket: list, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = exchange_client.config_path(repo)
    path.parent.mkdir(parents=True)
    # Python 3.14 bounds the C stack in bytes, not levels: 100 000 levels parse on Linux.
    path.write_text("[" * 1_000_000, encoding="utf-8")
    # Over the 64 KiB cap the file is refused unread; lift the cap so that json.loads meets
    # the nesting itself.
    monkeypatch.setattr(exchange_client, "MAX_CONFIG_BYTES", 2_000_000)
    for reply in _all_operations(repo):
        assert reply == {
            "ok": False,
            "error": "exchange_client_config_invalid",
            "detail": "json_too_deep",
        }
    assert no_socket == []


# --------------------------------------------------------------------------- shared join

MACHINE_URL = "http://machine-host:9"
MACHINE_TOKEN = "m" * 32
REPO_URL = "http://repo-host:1"
REPO_TOKEN = "r" * 32


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A home folder under tmp_path, which the client reads through its one _home()."""

    folder = tmp_path / "home"
    folder.mkdir()
    monkeypatch.setattr(exchange_client, "_home", lambda: folder)
    return folder


@pytest.fixture
def home_forbidden(monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse() -> Path:
        raise AssertionError("the home folder was consulted")

    monkeypatch.setattr(exchange_client, "_home", refuse)


def _machine_file(home: Path) -> Path:
    return home.joinpath(*exchange_client.MACHINE_PARTS, exchange_client.CONFIG_NAME)


def _machine(home: Path, url: str = MACHINE_URL, token: str = MACHINE_TOKEN, **extra: Any) -> Path:
    path = _machine_file(home)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"url": url, "token": token, **extra}), encoding="utf-8")
    return path


def _shared(root: Path, **extra: Any) -> Path:
    """A repository file that joins the shared address but also holds a url and token of
    its own, which must be ignored."""

    return _configure(root, REPO_URL, REPO_TOKEN, shared=True, **extra)


def _tree(root: Path) -> dict[str, bytes | None]:
    return {
        str(path.relative_to(root)): path.read_bytes() if path.is_file() else None
        for path in sorted(root.rglob("*"))
    }


def _clean(reply: Any, home: Path) -> None:
    """Neither the reply nor the status written from it names a token or the home folder."""

    text = json.dumps(reply) + json.dumps(exchange_client._sync_status(reply))
    assert MACHINE_TOKEN not in text and REPO_TOKEN not in text
    assert str(home) not in text, text


def test_shared_takes_url_and_token_from_the_machine_file_on_every_load(
    repo: Path, home: Path, no_socket: list
) -> None:
    _shared(repo, hub_id=HUB_ID, label="mine")
    machine = _machine(home)
    own = exchange_client.config_path(repo).read_bytes()
    config = exchange_client.load_config(repo)
    assert config == exchange_client.ExchangeConfig(
        url=MACHINE_URL, label="mine", token=MACHINE_TOKEN, hub_id=HUB_ID
    )
    # The machine file changes; the repository file does not, and the next load follows.
    _machine(home, "https://other-host:7/base", "n" * 40)
    again = exchange_client.load_config(repo)
    assert again == exchange_client.ExchangeConfig(
        url="https://other-host:7/base", label="mine", token="n" * 40, hub_id=HUB_ID
    )
    assert exchange_client.config_path(repo).read_bytes() == own
    assert machine.is_file() and no_socket == []


def test_not_shared_never_consults_the_home_folder(
    repo: Path, home_forbidden: None, no_socket: list
) -> None:
    assert _all_operations(repo) == [OFF] * 3, "no repository file: off, home untouched"
    for extra in ({}, {"shared": False}):
        _configure(repo, "http://exchange-host:9", "t" * 32, hub_id=HUB_ID, **extra)
        config = exchange_client.load_config(repo)
        assert config == exchange_client.ExchangeConfig(
            url="http://exchange-host:9", label=f"hub-{HUB_ID[:8]}", token="t" * 32, hub_id=HUB_ID
        )
    _configure(repo, "", "t" * 32, shared=False)
    assert _all_operations(repo) == [OFF] * 3
    assert no_socket == []


@pytest.mark.parametrize("value", ["yes", "true", 1, 0, None, [], {}])
def test_a_shared_marker_that_is_not_a_boolean_is_refused(
    repo: Path, home_forbidden: None, no_socket: list, value: Any
) -> None:
    _configure(repo, REPO_URL, REPO_TOKEN, hub_id=HUB_ID, shared=value)
    for reply in _all_operations(repo):
        assert reply == {
            "ok": False,
            "error": "exchange_client_config_invalid",
            "detail": "shared_not_a_boolean",
        }
    assert no_socket == []


def test_shared_hub_id_is_written_to_the_repository_file_only(
    repo: Path, home: Path, no_socket: list, owner_only_acl_blocked: bool
) -> None:
    if owner_only_acl_blocked:
        pytest.skip(OWNER_ONLY_LANE_SKIP_REASON)
    path = _shared(repo)
    own = json.loads(path.read_text(encoding="utf-8"))
    machine = _machine(home)
    machine_bytes = machine.read_bytes()
    home_tree = _tree(home)
    config = exchange_client.load_config(repo)
    assert isinstance(config, exchange_client.ExchangeConfig), config
    assert (config.url, config.token) == (MACHINE_URL, MACHINE_TOKEN)
    assert config.label == f"hub-{config.hub_id[:8]}"
    assert json.loads(path.read_text(encoding="utf-8")) == {**own, "hub_id": config.hub_id}
    for name, content in _tree(repo).items():
        assert content is None or (
            MACHINE_TOKEN.encode() not in content and MACHINE_URL.encode() not in content
        ), name
    assert machine.read_bytes() == machine_bytes and _tree(home) == home_tree
    again = exchange_client.load_config(repo)
    assert isinstance(again, exchange_client.ExchangeConfig) and again.hub_id == config.hub_id
    assert no_socket == []


def test_shared_without_a_usable_machine_address_is_off_and_writes_nothing(
    repo: Path, home: Path, no_socket: list
) -> None:
    path = _shared(repo)
    own = path.read_bytes()
    assert _all_operations(repo) == [OFF] * 3, "no machine folder"
    assert exchange_client.sync(repo) == OFF
    assert _tree(home) == {}
    for state in ("empty folder", "empty url", "blank url"):
        if state == "empty folder":
            _machine_file(home).parent.mkdir(parents=True)
        else:
            _machine(home, "" if state == "empty url" else "   ", MACHINE_TOKEN)
        assert _all_operations(repo) == [OFF] * 3, state
        assert exchange_client.sync(repo) == OFF, state
    assert path.read_bytes() == own, "no hub_id is generated while off"
    assert not exchange_client.inbox_dir(repo).exists()
    assert not path.with_name("sync_status.json").exists()
    assert no_socket == []


def test_shared_repository_with_no_machine_file_makes_the_sync_loop_do_nothing(
    repo: Path, home: Path, no_socket: list, caplog: pytest.LogCaptureFixture
) -> None:
    from aiworkhub import exchange_sync

    _shared(repo)
    with caplog.at_level(logging.DEBUG):
        exchange_sync.ExchangeSync(repo)._cycle()
    assert caplog.records == []
    assert not exchange_client.config_path(repo).with_name("sync_status.json").exists()
    assert no_socket == [] and _tree(home) == {}


@pytest.mark.parametrize(
    ("raw", "detail"),
    [
        (b"\xff\xfe", "not_utf8"),
        (b"{not json", "json_syntax"),
        (b"[]", "not_an_object"),
        # An explicit id: pytest would otherwise put 64 KiB of spaces in the test's name.
        pytest.param(
            b" " * (exchange_client.MAX_CONFIG_BYTES + 1),
            "too_large:limit_65536_bytes",
            id="too_large",
        ),
        (json.dumps({"url": 5, "token": MACHINE_TOKEN}).encode(), "url_not_a_string"),
        (json.dumps({"url": MACHINE_URL, "token": 5}).encode(), "token_not_a_string"),
    ],
)
def test_an_unusable_machine_file_is_refused_under_its_own_name(
    repo: Path, home: Path, no_socket: list, raw: bytes, detail: str
) -> None:
    _shared(repo, hub_id=HUB_ID)
    path = _machine(home)
    path.write_bytes(raw)
    for reply in _all_operations(repo):
        assert reply == {
            "ok": False,
            "error": "exchange_machine_config_invalid",
            "detail": detail,
        }
        _clean(reply, home)
    assert path.read_bytes() == raw and no_socket == []


def test_a_machine_file_that_is_a_directory_or_too_deep_is_refused(
    repo: Path, home: Path, no_socket: list, monkeypatch: pytest.MonkeyPatch
) -> None:
    _shared(repo, hub_id=HUB_ID)
    path = _machine_file(home)
    path.mkdir(parents=True)
    for reply in _all_operations(repo):
        assert reply == {
            "ok": False,
            "error": "exchange_machine_config_invalid",
            "detail": "not_a_file",
        }
    path.rmdir()
    path.write_text("[" * 1_000_000, encoding="utf-8")
    monkeypatch.setattr(exchange_client, "MAX_CONFIG_BYTES", 2_000_000)
    for reply in _all_operations(repo):
        assert reply == {
            "ok": False,
            "error": "exchange_machine_config_invalid",
            "detail": "json_too_deep",
        }
    assert no_socket == []


@pytest.mark.parametrize("linked", [".aiworkhub", ".aiworkhub/exchange"])
def test_a_link_in_the_machine_path_is_refused_as_unsafe(
    tmp_path: Path, repo: Path, home: Path, no_socket: list, linked: str
) -> None:
    _shared(repo, hub_id=HUB_ID)
    outside = tmp_path / "outside"
    _link_dir(home / linked, outside)
    machine = (outside / "exchange" if linked == ".aiworkhub" else outside) / "client.json"
    machine.parent.mkdir(parents=True, exist_ok=True)
    machine.write_text(
        json.dumps({"url": MACHINE_URL, "token": MACHINE_TOKEN}), encoding="utf-8"
    )
    before = machine.read_bytes()
    for reply in _all_operations(repo):
        assert reply["ok"] is False and reply["error"] == "exchange_machine_config_unsafe", reply
        _clean(reply, home)
    assert machine.read_bytes() == before and no_socket == []


def test_a_bad_machine_address_or_key_keeps_the_ordinary_names(
    repo: Path, home: Path, no_socket: list
) -> None:
    _shared(repo, hub_id=HUB_ID)
    cases = [
        ({"url": "ftp://exchange-host/", "token": MACHINE_TOKEN}, "exchange_url_invalid"),
        ({"url": MACHINE_URL}, "exchange_token_missing"),
        ({"url": MACHINE_URL, "token": "short"}, "exchange_token_invalid"),
    ]
    path = _machine(home)
    for content, error in cases:
        path.write_text(json.dumps(content), encoding="utf-8")
        for reply in _all_operations(repo):
            assert reply["ok"] is False and reply["error"] == error, (content, reply)
            _clean(reply, home)
    assert no_socket == []


def test_the_generated_hub_id_is_written_back_owner_only(
    repo: Path, no_socket: list, owner_only_acl_blocked: bool
) -> None:
    if owner_only_acl_blocked:
        pytest.skip(OWNER_ONLY_LANE_SKIP_REASON)
    path = _configure(repo, "http://exchange-host:9", "t" * 32)
    config = exchange_client.load_config(repo)
    assert isinstance(config, exchange_client.ExchangeConfig), config
    assert len(config.hub_id) == 16 and int(config.hub_id, 16) >= 0, "secrets.token_hex(8)"
    assert config.label == f"hub-{config.hub_id[:8]}"
    saved = json.loads(path.read_text(encoding="utf-8"))
    assert saved["hub_id"] == config.hub_id and saved["token"] == "t" * 32
    assert saved["url"] == "http://exchange-host:9"
    _assert_owner_only(path)
    assert [entry.name for entry in path.parent.iterdir()] == ["client.json"], "temp renamed"
    # Generated once: the next load reads it back and writes nothing.
    before = path.read_bytes()
    again = exchange_client.load_config(repo)
    assert isinstance(again, exchange_client.ExchangeConfig) and again.hub_id == config.hub_id
    assert path.read_bytes() == before
    assert no_socket == []


def test_an_owner_only_failure_writes_no_token_and_leaves_no_temp_file(
    repo: Path, no_socket: list, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The Windows path on any platform: without SystemRoot there is no icacls to run, so
    # the ACL cannot be set and the write must fail closed.
    path = _configure(repo, "http://exchange-host:9", "t" * 32)
    before = path.read_bytes()
    monkeypatch.setattr(exchange_client, "_OWNER_ONLY_BY_ACL", True)
    monkeypatch.delenv("SystemRoot", raising=False)
    for reply in _all_operations(repo):
        assert reply == {
            "ok": False,
            "error": "exchange_client_acl_failed",
            "detail": "system_root_unset",
        }
    assert path.read_bytes() == before, "no hub_id and no token were written"
    assert [entry.name for entry in path.parent.iterdir()] == ["client.json"], "temp deleted"
    assert no_socket == []


@pytest.mark.skipif(
    sys.platform != "win32", reason="win32: only Windows grants client.json through icacls"
)
def test_the_acl_principal_is_the_process_token_account_never_the_environment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import ctypes

    runs: list[list[str]] = []

    def fake_run(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess:
        runs.append(list(argv))
        return subprocess.CompletedProcess(argv, 0)

    class FakeAdvapi32:
        """GetUserNameW answering ``account``, or failing with ERROR_NONE_MAPPED (1332)."""

        def __init__(self, account: str | None) -> None:
            self.account = account

        def GetUserNameW(self, buffer: Any, size: Any) -> int:  # noqa: N802 - the Win32 name
            if self.account is None:
                ctypes.set_last_error(1332)
                return 0
            buffer.value = self.account
            return 1

    # getpass.getuser() would answer the first of these that is set.
    for variable in ("LOGNAME", "USER", "LNAME", "USERNAME"):
        monkeypatch.setenv(variable, "env-chosen-principal")
    monkeypatch.setattr(exchange_client.subprocess, "run", fake_run)
    monkeypatch.setattr(ctypes, "WinDLL", lambda name, **kwargs: FakeAdvapi32("token-account"))
    target = tmp_path / "client.json"
    exchange_client._restrict_to_owner(target)
    [argv] = runs
    assert argv[1:] == [str(target), "/inheritance:r", "/grant:r", "token-account:F"]
    assert not any("env-chosen-principal" in part for part in argv)

    # GetUserNameW failing fails closed, named by its error code, and icacls never runs.
    monkeypatch.setattr(ctypes, "WinDLL", lambda name, **kwargs: FakeAdvapi32(None))
    with pytest.raises(exchange_client._AclRefused, match=r"^user_unknown:winerror_1332$"):
        exchange_client._restrict_to_owner(target)
    assert len(runs) == 1


def test_writes_under_a_symlink_or_junction_are_refused(
    tmp_path: Path, no_socket: list, monkeypatch: pytest.MonkeyPatch
) -> None:
    token = "t" * 32
    # client.json read through a linked exchange directory: the hub_id write-back refuses.
    linked = _new_repo(tmp_path, "linked")
    outside = tmp_path / "outside"
    _link_dir(linked.joinpath(*exchange_client.EXCHANGE_PARTS), outside)
    (outside / "client.json").write_text(
        json.dumps({"url": "http://exchange-host:9", "token": token}), encoding="utf-8"
    )
    before = (outside / "client.json").read_bytes()
    reply = exchange_client.load_config(linked)
    assert isinstance(reply, dict) and reply["error"] == "exchange_client_config_unsafe", reply
    assert (outside / "client.json").read_bytes() == before
    assert [entry.name for entry in outside.iterdir()] == ["client.json"]

    # A linked inbox: the pull refuses before it writes a single row.
    inboxed = _new_repo(tmp_path, "inboxed")
    _configure(inboxed, "http://exchange-host:9", token, hub_id=HUB_ID)
    outside_inbox = tmp_path / "outside-inbox"
    _link_dir(exchange_client.inbox_dir(inboxed), outside_inbox)

    def fake_request(config: Any, method: str, path: str, payload: Any = None) -> dict[str, Any]:
        return {"ok": True, "body": {"problems": [{"id": 7, "title": "x"}], "truncated": False}}

    monkeypatch.setattr(exchange_client, "_request", fake_request)
    reply = exchange_client.pull_problems(inboxed)
    assert reply["ok"] is False and reply["error"] == "exchange_inbox_unsafe", reply
    assert list(outside_inbox.iterdir()) == []
    assert no_socket == []


UNSAFE_CONFIG = "exchange_client_config_unsafe"


def test_a_file_where_an_exchange_directory_belongs_is_refused_unread(
    tmp_path: Path, no_socket: list
) -> None:
    # Every component from the repository root down is checked before client.json is read.
    for depth, part in enumerate(exchange_client.EXCHANGE_PARTS, start=1):
        root = _new_repo(tmp_path, f"file-at-{depth}")
        blocker = root.joinpath(*exchange_client.EXCHANGE_PARTS[:depth])
        blocker.parent.mkdir(parents=True, exist_ok=True)
        blocker.write_text("not a directory", encoding="utf-8")
        for reply in _all_operations(root):
            assert reply["ok"] is False and reply["error"] == UNSAFE_CONFIG, (part, reply)
        assert blocker.read_text(encoding="utf-8") == "not a directory", part
    assert no_socket == []


def test_a_link_at_any_level_above_client_json_is_refused_unread(
    tmp_path: Path, no_socket: list
) -> None:
    # Each link's target holds a usable client.json with its hub_id: read through the link
    # it would load and need no write-back, so only the read walk can refuse it.
    usable = {"url": "http://exchange-host:9", "token": "t" * 32, "hub_id": HUB_ID}
    for depth, part in enumerate(exchange_client.EXCHANGE_PARTS, start=1):
        root = _new_repo(tmp_path, f"link-at-{depth}")
        outside = tmp_path / f"outside-{depth}"
        _link_dir(root.joinpath(*exchange_client.EXCHANGE_PARTS[:depth]), outside)
        target = outside.joinpath(*exchange_client.EXCHANGE_PARTS[depth:], exchange_client.CONFIG_NAME)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(json.dumps(usable), encoding="utf-8")
        reply = exchange_client.load_config(root)
        assert isinstance(reply, dict) and reply["error"] == UNSAFE_CONFIG, (part, reply)
    assert no_socket == []


NOT_A_FILE = {"ok": False, "error": "exchange_client_config_invalid", "detail": "not_a_file"}


def _link_file(link: Path, target: Path) -> None:
    """Make ``link`` a symlink to the file ``target``; skips with the
    sandbox_capability_denied cause where that needs a privilege (Windows) or is denied."""

    link.parent.mkdir(parents=True, exist_ok=True)
    try:
        link.symlink_to(target)
    except OSError as exc:
        pytest.skip(f"sandbox_capability_denied:symlink:{type(exc).__name__}")


def _make_fifo(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.mkfifo(path)
    except OSError as exc:
        pytest.skip(f"sandbox_capability_denied:mkfifo:{type(exc).__name__}")


def _load_config_within(root: Path, seconds: float) -> Any:
    """``load_config(root)`` on a daemon thread; the test fails if it is still blocked
    after ``seconds`` -- opening a FIFO without O_NONBLOCK waits for a writer forever."""

    replies: list[Any] = []
    reader = threading.Thread(
        target=lambda: replies.append(exchange_client.load_config(root)), daemon=True
    )
    reader.start()
    reader.join(timeout=seconds)
    assert not reader.is_alive(), f"reading {root.name}'s client.json blocked"
    return replies[0]


def test_client_json_and_inbox_rows_behind_a_link_are_refused_unread(
    tmp_path: Path, no_socket: list, monkeypatch: pytest.MonkeyPatch
) -> None:
    # client.json itself a directory link -- a junction on Windows, which needs no
    # privilege, a symlink elsewhere -- is refused by name before anything is opened.
    linked = _new_repo(tmp_path, "linked")
    _link_dir(exchange_client.config_path(linked), tmp_path / "a-directory")
    assert _all_operations(linked) == [NOT_A_FILE] * 3

    # An inbox row that is a link: the pull refuses by name and writes nothing through it.
    inboxed = _new_repo(tmp_path, "inboxed")
    _configure(inboxed, "http://exchange-host:9", "t" * 32, hub_id=HUB_ID)
    row_target = tmp_path / "row-target"
    _link_dir(exchange_client.inbox_dir(inboxed) / "7.json", row_target)

    def fake_request(config: Any, method: str, path: str, payload: Any = None) -> dict[str, Any]:
        return {"ok": True, "body": {"problems": [{"id": 7, "title": "x"}], "truncated": False}}

    monkeypatch.setattr(exchange_client, "_request", fake_request)
    reply = exchange_client.pull_problems(inboxed)
    assert reply == {"ok": False, "error": "exchange_inbox_unreadable", "detail": "not_a_file"}
    assert list(row_target.iterdir()) == []
    assert no_socket == []


def test_client_json_symlinked_to_a_file_or_a_fifo_is_refused_unread(
    tmp_path: Path, no_socket: list
) -> None:
    # A usable config behind the link: reading through it would yield an ExchangeConfig.
    elsewhere = tmp_path / "elsewhere.json"
    elsewhere.write_text(
        json.dumps({"url": "http://exchange-host:9", "token": "t" * 32, "hub_id": HUB_ID}),
        encoding="utf-8",
    )
    file_link = _new_repo(tmp_path, "file-link")
    _link_file(exchange_client.config_path(file_link), elsewhere)
    assert _all_operations(file_link) == [NOT_A_FILE] * 3
    assert no_socket == []
    if hasattr(os, "mkfifo"):
        # POSIX: client.json a FIFO, or a symlink to one, is refused and never blocks.
        plain = _new_repo(tmp_path, "fifo")
        _make_fifo(exchange_client.config_path(plain))
        fifo_link = _new_repo(tmp_path, "fifo-link")
        _make_fifo(tmp_path / "elsewhere.fifo")
        _link_file(exchange_client.config_path(fifo_link), tmp_path / "elsewhere.fifo")
        for root in (plain, fifo_link):
            assert _load_config_within(root, 10.0) == NOT_A_FILE, root.name
            assert _all_operations(root) == [NOT_A_FILE] * 3, root.name
        assert no_socket == []


@pytest.mark.parametrize(
    "conditions",
    [
        {"file": "src/aiworkhub/server.py"},
        {"where": "c:\\work"},
        {"drive": "D:"},
        {"src/x": "1"},
        {"nested": {"a": 1}},
        {"listed": [1]},
        {"none": None},
        {"nan": float("nan")},
        {"": "x"},
    ],
)
def test_conditions_take_scalars_and_never_a_path(
    repo: Path, no_socket: list, conditions: dict
) -> None:
    # A known hub_id: the owner-only write-back of a generated one is tested on its own.
    _configure(repo, "http://exchange-host:9", "t" * 32, hub_id=HUB_ID)
    reply = exchange_client.push_report(repo, _report(conditions=conditions))
    assert reply["error"] == "exchange_report_invalid", reply
    assert reply["detail"].startswith("conditions[0]:"), reply
    with pytest.raises(ValueError):
        exchange_client.signature("tool-x", "timeout", conditions)
    assert no_socket == []


def test_report_shape_is_checked_before_any_socket(repo: Path, no_socket: list) -> None:
    _configure(repo, "http://exchange-host:9", "t" * 32, hub_id=HUB_ID)
    cases = [
        (_report(hub_id="mine"), "unknown_fields:hub_id"),
        (_report(unmeasured=True), "measured_and_unmeasured_are_exclusive"),
        (_unmeasured(unmeasured=False), "unmeasured_must_be_true"),
        (_report(title="  "), "title_missing_or_blank"),
        ("not a report", "report_not_an_object"),
    ]
    for report, detail in cases:
        reply = exchange_client.push_report(repo, report)
        assert reply == {"ok": False, "error": "exchange_report_invalid", "detail": detail}
    assert no_socket == []


def test_a_lone_surrogate_is_refused_by_name_before_any_socket(
    repo: Path, no_socket: list
) -> None:
    """UTF-8 cannot encode a lone surrogate: in tool or kind it would break the signature,
    anywhere else the body. Each is refused as exchange_report_invalid, before the
    private-names scan or the hello; so is a body JSON cannot carry (a NaN)."""

    _configure(repo, "http://exchange-host:9", "t" * 32, hub_id=HUB_ID)
    cases = [
        (_report(tool="tool-\ud800"), "tool_not_utf8"),
        (_report(kind="\udfff"), "kind_not_utf8"),
        (_report(title="lone \ud800 title"), "title_not_utf8"),
        (_report(opinion="lone \udc00 opinion"), "report_not_utf8"),
        (_report(measured={"occurrences": float("nan")}), "report_not_json:ValueError"),
    ]
    for report, detail in cases:
        reply = exchange_client.push_report(repo, report)
        assert reply == {"ok": False, "error": "exchange_report_invalid", "detail": detail}
    # signature() names the cause in a ValueError, never the codec's own error text.
    for tool, kind, cause in (
        ("tool-\ud800", "timeout", "tool_not_utf8"),
        ("tool-x", "\udfff", "kind_not_utf8"),
    ):
        with pytest.raises(ValueError, match=f"^{cause}$"):
            exchange_client.signature(tool, kind, {"os": "linux"})
    assert no_socket == []


# --------------------------------------------------------------------------- push


def test_push_round_trip_merges_by_signature(
    live: Live, repo: Path, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    # A seeded hub_id: generating and persisting one owner-only is the subject of
    # test_the_generated_hub_id_is_written_back_owner_only.
    hub_id = _fresh_hub_id()
    path = _configure(repo, live.url, live.token, hub_id=hub_id)
    before = path.read_bytes()
    first = exchange_client.push_report(repo, _report())
    assert first["ok"] is True and first["merged"] is False, first
    assert first["problem_id"].isdigit()
    assert path.read_bytes() == before, "a known hub_id is never written back"

    # The same tool, kind and conditions merge: 3 and "3" sign alike, key order is irrelevant.
    second = exchange_client.push_report(
        repo, _report(title="other wording", conditions={"attempts": "3", "os": "linux"})
    )
    assert second == {"ok": True, "problem_id": first["problem_id"], "merged": True}
    other = exchange_client.push_report(repo, _unmeasured(kind="crash"))
    assert other["ok"] is True and other["merged"] is False
    assert other["problem_id"] != first["problem_id"]

    canonical = json.dumps({"attempts": "3", "os": "linux"}, sort_keys=True, separators=(",", ":"))
    expected = hashlib.sha256(f"tool-x\ntimeout\n{canonical}".encode()).hexdigest()
    assert exchange_client.signature("tool-x", "timeout", {"os": "linux", "attempts": 3}) == expected
    padded = exchange_client.signature(" tool-x ", " timeout ", {"os": "linux", "attempts": 3})
    assert padded == expected, "signature() strips tool and kind as push_report does"
    problems = {str(item["id"]): item for item in live.store.list_problems(None)["problems"]}
    assert problems[first["problem_id"]]["signature"] == expected
    assert problems[first["problem_id"]]["evidence_count"] == 2
    assert problems[other["problem_id"]]["unmeasured_count"] == 1
    [hub] = live.store.list_hubs()["hubs"]
    assert hub["hub_id"] == hub_id and hub["label"] == f"hub-{hub_id[:8]}"
    assert hub["version"] == __version__
    for reply in (first, second, other):
        assert live.token not in json.dumps(reply)
    assert live.token not in caplog.text


def test_hello_is_sent_once_per_process(
    live: Live, repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _configure(repo, live.url, live.token, hub_id=_fresh_hub_id(), label="lab hub")
    paths: list[str] = []
    real = exchange_client._request

    def recording(config: Any, method: str, path: str, payload: Any = None) -> dict[str, Any]:
        paths.append(path)
        return real(config, method, path, payload)

    monkeypatch.setattr(exchange_client, "_request", recording)
    assert exchange_client.push_report(repo, _report())["ok"] is True
    assert exchange_client.push_report(repo, _report(kind="other"))["ok"] is True
    assert paths == ["/hello", "/reports", "/reports"]
    [hub] = live.store.list_hubs()["hubs"]
    assert hub["label"] == "lab hub"
    info = exchange_client.hello_cache_info()
    assert 1 <= info["entries"] <= info["limit"] and info["hits"] >= 1


def test_private_name_hit_is_refused_before_any_network_call(
    live: Live, repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _deny(repo)
    hub_id = _fresh_hub_id()
    _configure(repo, live.url, live.token, hub_id=hub_id)
    calls: list = []
    real_create = socket.create_connection

    def recording(*args: Any, **kwargs: Any) -> Any:
        calls.append(args[:1])
        return real_create(*args, **kwargs)

    monkeypatch.setattr(socket, "create_connection", recording)
    refused = exchange_client.push_report(repo, _report(title=f"{PRIVATE_NAME} checkout hangs"))
    assert refused == {
        "ok": False,
        "error": "private_name_refused",
        "detail": "private_name_in_tracked_store:exchange_report.title",
    }
    in_condition = exchange_client.push_report(
        repo, _report(conditions={"customer": PRIVATE_NAME.lower()})
    )
    assert in_condition["detail"] == "private_name_in_tracked_store:exchange_report.conditions"
    _configure(repo, live.url, live.token, hub_id=hub_id, label=f"{PRIVATE_NAME} hub")
    in_label = exchange_client.push_report(repo, _report())
    assert in_label["detail"] == "private_name_in_tracked_store:exchange_hello.label"
    for reply in (refused, in_condition, in_label):
        assert PRIVATE_NAME.lower() not in json.dumps(reply).lower()
    assert calls == [], "refused before any connection"
    assert live.store.list_problems(None)["problems"] == []
    assert live.store.list_hubs()["hubs"] == []


# --------------------------------------------------------------------------- pull


def test_pull_writes_the_inbox_dedupes_and_flags_private_names(
    live: Live, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(exchange_client, "_developer_hub", lambda root: True)  # only it marks
    sender = _new_repo(tmp_path, "sender")
    receiver = _new_repo(tmp_path, "receiver")
    _configure(sender, live.url, live.token, hub_id=_fresh_hub_id())
    _configure(receiver, live.url, live.token, hub_id=_fresh_hub_id())
    _deny(receiver)
    flagged_id = exchange_client.push_report(sender, _report(title=f"{PRIVATE_NAME} build breaks"))[
        "problem_id"
    ]
    clean_id = exchange_client.push_report(sender, _report(kind="crash"))["problem_id"]

    first = exchange_client.pull_problems(receiver)
    assert first == {
        "ok": True,
        "pulled": 2,
        "new": 2,
        "flagged": 1,
        "rejected": 0,
        "rejected_reasons": {},
        "truncated": False,
        "inbox_dir": INBOX_RELATIVE,
    }
    assert PRIVATE_NAME not in json.dumps(first), "counts only, no bodies"
    inbox = exchange_client.inbox_dir(receiver)
    assert sorted(path.name for path in inbox.iterdir()) == sorted(
        [f"{flagged_id}.json", f"{clean_id}.json"]
    )
    flagged = json.loads((inbox / f"{flagged_id}.json").read_text(encoding="utf-8"))
    assert flagged["problem_id"] == flagged_id and flagged["private_name_hit"] is True
    assert flagged["private_name_detail"] == "private_name_in_tracked_store:exchange_problem.title"
    assert flagged["problem"]["title"].startswith(PRIVATE_NAME), "flagged, never dropped"
    clean = json.loads((inbox / f"{clean_id}.json").read_text(encoding="utf-8"))
    assert clean["private_name_hit"] is False and clean["problem"]["kind"] == "crash"

    # The first pull marked both problems 'pulled' on the server (RM-70): a "new" pull now
    # finds none, and the row the next full pull sees is rewritten once with that status.
    assert exchange_client.pull_problems(receiver)["pulled"] == 0
    assert exchange_client.pull_problems(receiver, status="pulled")["pulled"] == 2
    assert exchange_client.pull_problems(receiver, status="") == {**first, "new": 0}

    before = _inbox_state(inbox)
    assert exchange_client.pull_problems(receiver, status="") == {**first, "new": 0}
    assert _inbox_state(inbox) == before, "an unchanged row is not rewritten"

    # A confirmation changes one problem on the server: only its row is rewritten.
    assert exchange_client.confirm_fix(sender, clean_id, "still_present")["ok"] is True
    assert exchange_client.pull_problems(receiver, status="") == {**first, "new": 0}
    after = _inbox_state(inbox)
    assert after[f"{flagged_id}.json"] == before[f"{flagged_id}.json"]
    assert after[f"{clean_id}.json"][1] != before[f"{clean_id}.json"][1]
    rewritten = json.loads((inbox / f"{clean_id}.json").read_text(encoding="utf-8"))
    assert rewritten["problem"]["confirmations"]["still_present"] == 1

    assert exchange_client.pull_problems(receiver, status="fixed")["pulled"] == 0
    assert exchange_client.pull_problems(receiver, status="")["pulled"] == 2
    bogus = exchange_client.pull_problems(receiver, status="bogus")
    assert bogus["error"] == "exchange_status_invalid"


def test_pull_rejects_hostile_problem_ids(
    repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _configure(repo, "http://exchange-host:9", "t" * 32, hub_id=HUB_ID)
    hostile: list[Any] = ["../x", "..\\x", "a/b", "", "x" * 65, "CON", "nul", True, None, 1.5]
    problems: list[Any] = [{"id": value, "title": "hostile"} for value in hostile]
    problems += ["not an object", {"id": 7, "title": "fine"}]
    seen: list[tuple[str, str]] = []

    def fake_request(config: Any, method: str, path: str, payload: Any = None) -> dict[str, Any]:
        seen.append((method, path))
        return {"ok": True, "body": {"problems": problems, "truncated": False}}

    monkeypatch.setattr(exchange_client, "_request", fake_request)
    reply = exchange_client.pull_problems(repo)
    assert reply == {
        "ok": True,
        "pulled": 1,
        "new": 1,
        "flagged": 0,
        "rejected": len(hostile) + 1,
        "rejected_reasons": {"problem_id_invalid": len(hostile), "problem_not_an_object": 1},
        "truncated": False,
        "inbox_dir": INBOX_RELATIVE,
    }
    # The pull says hello first, once per process (NF-2026-02938): the hub may already be known.
    assert [call for call in seen if call[0] != "POST"] == [("GET", "/problems?status=new")]
    assert seen[-1] == ("GET", "/problems?status=new")
    assert [path.name for path in exchange_client.inbox_dir(repo).iterdir()] == ["7.json"]
    written = {path.name for path in tmp_path.rglob("*") if path.is_file()}
    assert written == {"client.json", "7.json"}, "nothing lands outside the inbox"


def test_pull_validates_and_encodes_every_row_before_writing_any(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _configure(repo, "http://exchange-host:9", "t" * 32, hub_id=HUB_ID)
    problems: list[Any] = [
        # Equal once casefolded: on a case-insensitive file system one would overwrite the
        # other, so neither is written. The same id twice collides the same way.
        {"id": "Ab", "title": "one"},
        {"id": "aB", "title": "two"},
        {"id": "dup", "title": "first"},
        {"id": "dup", "title": "second"},
        # A lone surrogate cannot be encoded; it sorts before the good row and must not
        # stop it from being written.
        {"id": "broken", "title": "lone \ud800 surrogate"},
        {"id": "MixedCase", "title": "kept"},
    ]

    def fake_request(config: Any, method: str, path: str, payload: Any = None) -> dict[str, Any]:
        return {"ok": True, "body": {"problems": problems, "truncated": False}}

    monkeypatch.setattr(exchange_client, "_request", fake_request)
    reply = exchange_client.pull_problems(repo)
    assert reply == {
        "ok": True,
        "pulled": 1,
        "new": 1,
        "flagged": 0,
        "rejected": 5,
        "rejected_reasons": {"problem_id_case_collision": 4, "problem_unencodable": 1},
        "truncated": False,
        "inbox_dir": INBOX_RELATIVE,
    }
    inbox = exchange_client.inbox_dir(repo)
    assert [path.name for path in inbox.iterdir()] == ["mixedcase.json"], "named casefolded"
    row = json.loads((inbox / "mixedcase.json").read_text(encoding="utf-8"))
    assert row["problem_id"] == "MixedCase" and row["problem"]["title"] == "kept"


def test_replies_over_the_cap_are_refused(
    live: Live, repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _configure(repo, live.url, live.token, hub_id=_fresh_hub_id())
    assert exchange_client.push_report(repo, _report())["ok"] is True
    monkeypatch.setattr(exchange_client, "MAX_RESPONSE_BYTES", 16)
    reply = exchange_client.pull_problems(repo)
    assert reply == {"ok": False, "error": "exchange_response_too_large", "detail": "limit_16_bytes"}
    assert not exchange_client.inbox_dir(repo).exists()


# --------------------------------------------------------------------------- confirm


def test_confirm_posts_a_verdict_the_server_lists(live: Live, repo: Path) -> None:
    path = _configure(repo, live.url, live.token, hub_id=_fresh_hub_id())
    problem_id = exchange_client.push_report(repo, _report())["problem_id"]
    hub_id = json.loads(path.read_text(encoding="utf-8"))["hub_id"]

    reply = exchange_client.confirm_fix(repo, problem_id, "confirmed_fixed")
    assert reply == {
        "ok": True,
        "problem_id": problem_id,
        "verdict": "confirmed_fixed",
        "version": __version__,
    }
    [problem] = live.store.list_problems(None)["problems"]
    assert problem["confirmations"]["confirmed_fixed"] == 1
    [detail] = problem["confirmation_details"]
    assert (detail["hub_id"], detail["version"], detail["verdict"]) == (
        hub_id,
        __version__,
        "confirmed_fixed",
    )
    # One row per problem, hub and version: the latest verdict wins.
    assert exchange_client.confirm_fix(repo, int(problem_id), "still_present")["ok"] is True
    [problem] = live.store.list_problems(None)["problems"]
    assert problem["confirmations"] == {"confirmed_fixed": 0, "still_present": 1, "not_observed": 0}

    assert exchange_client.confirm_fix(repo, problem_id, "fixed")["error"] == "exchange_verdict_invalid"
    hostile = exchange_client.confirm_fix(repo, "../x", "not_observed")
    assert hostile["error"] == "exchange_problem_id_invalid"
    missing = exchange_client.confirm_fix(repo, "999999", "not_observed")
    assert missing["error"] == "exchange_http_404" and missing["detail"].startswith("not_found")
    assert live.token not in json.dumps(missing)


# --------------------------------------------------------------------------- transport


def test_unreachable_server_returns_exchange_unreachable_within_the_timeout(repo: Path) -> None:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    token = "nf02841-" + secrets.token_hex(16)
    _configure(repo, f"http://127.0.0.1:{port}", token, hub_id=HUB_ID)
    started = time.monotonic()
    reply = exchange_client.push_report(repo, _report())
    elapsed = time.monotonic() - started
    assert reply["ok"] is False and reply["error"] == "exchange_unreachable", reply
    assert elapsed < exchange_client.TIMEOUT_SECONDS + 1.0, elapsed
    assert token not in json.dumps(reply)


def test_a_wrong_token_is_http_401_and_never_echoed(
    live: Live, repo: Path, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    wrong = "wrong-" + secrets.token_hex(16)
    _configure(repo, live.url, wrong, hub_id=_fresh_hub_id())
    for reply in _all_operations(repo):
        assert reply["ok"] is False and reply["error"] == "exchange_http_401", reply
        assert wrong not in json.dumps(reply) and live.token not in json.dumps(reply)
    assert wrong not in caplog.text and live.token not in caplog.text
    assert live.store.list_hubs()["hubs"] == []


@dataclass
class Fake:
    """A scripted stdlib HTTP server: every request gets ``body`` as a JSON reply with
    ``status`` (200 unless a test sets another), or, with ``trickle``, a head promising
    TRICKLE_BYTES and then one byte per interval, or, with ``drip_head``, a 200 head itself
    one byte per DRIP_INTERVAL_SECONDS."""

    url: str
    body: bytes = b"{}"
    status: int = 200
    trickle: bool = False
    drip_head: bool = False
    sent: int = 0


TRICKLE_BYTES = 200
TRICKLE_INTERVAL_SECONDS = 0.05
DRIP_HEAD = b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: 2\r\n\r\n{}"
DRIP_STATUS_LINE_BYTES = len(b"HTTP/1.1 200 OK\r\n")
DRIP_INTERVAL_SECONDS = 0.3


@pytest.fixture
def fake(monkeypatch: pytest.MonkeyPatch) -> Iterator[Fake]:
    # The two deadline tests below set their own short TIMEOUT_SECONDS after this one.
    monkeypatch.setattr(exchange_client, "TIMEOUT_SECONDS", LOCAL_ROUND_TRIP_TIMEOUT_SECONDS)
    state = Fake(url="")
    stop = threading.Event()

    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, *args: Any) -> None:
            return None

        def do_GET(self) -> None:
            self._answer()

        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length") or 0)
            self.rfile.read(length)
            self._answer()

        def _answer(self) -> None:
            if state.drip_head:
                self._drip_head()
                return
            self.send_response(state.status)
            self.send_header("Content-Type", "application/json")
            if not state.trickle:
                self.send_header("Content-Length", str(len(state.body)))
                self.end_headers()
                self.wfile.write(state.body)
                return
            self.send_header("Content-Length", str(TRICKLE_BYTES))
            self.end_headers()
            for _ in range(TRICKLE_BYTES):
                if stop.wait(TRICKLE_INTERVAL_SECONDS):
                    return
                try:
                    self.wfile.write(b" ")
                except OSError:
                    return
                state.sent += 1

        def _drip_head(self) -> None:
            # The response head itself, one byte per interval, each straight to the socket.
            for byte in DRIP_HEAD:
                if stop.wait(DRIP_INTERVAL_SECONDS):
                    return
                try:
                    self.wfile.write(bytes([byte]))
                except OSError:
                    return
                state.sent += 1

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(
        target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True
    )
    thread.start()
    try:
        host, port = server.server_address[:2]
        state.url = f"http://{host}:{port}"
        yield state
    finally:
        stop.set()
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_a_trickling_body_is_cut_off_at_the_one_request_deadline(
    fake: Fake, repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Every byte arrives well inside a per-read socket timeout, so only a deadline for the
    # whole request ends the read: the full body would take TRICKLE_BYTES intervals.
    _configure(repo, fake.url, "t" * 32, hub_id=HUB_ID)
    # The hello is said once per process: say it now, so the trickled request is the GET.
    exchange_client.pull_problems(repo)
    fake.trickle = True
    monkeypatch.setattr(exchange_client, "TIMEOUT_SECONDS", 0.5)
    reply = exchange_client.pull_problems(repo)
    assert reply == {"ok": False, "error": "exchange_timeout", "detail": "limit_0.5_seconds"}
    assert fake.sent < TRICKLE_BYTES, "the client gave up before the body was complete"
    assert not exchange_client.inbox_dir(repo).exists()


def test_a_dripping_status_line_is_cut_off_at_the_one_request_deadline(
    fake: Fake, repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Each head byte arrives well inside any per-operation socket timeout, so without one
    # deadline over the whole request the status line alone would take over 5 s and the
    # head over 20 s. The watchdog cuts the connection at the deadline instead.
    _configure(repo, fake.url, "t" * 32, hub_id=HUB_ID)
    fake.drip_head = True
    monkeypatch.setattr(exchange_client, "TIMEOUT_SECONDS", 1.0)
    reply = exchange_client.pull_problems(repo)
    assert reply == {"ok": False, "error": "exchange_timeout", "detail": "limit_1_seconds"}
    assert fake.sent < DRIP_STATUS_LINE_BYTES, "cut off inside the status line"
    assert not exchange_client.inbox_dir(repo).exists()


def test_an_error_body_is_read_while_the_watchdog_is_still_armed(
    fake: Fake, repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A 4xx body shares the request's one deadline: it is read, or capped, while the
    # watchdog that cuts the connection at the deadline is still armed, and only then is
    # the watchdog disarmed.
    _configure(repo, fake.url, "t" * 32, hub_id=HUB_ID)
    fake.status = 404
    fake.body = json.dumps({"error": "not_found", "reason": "no such problem"}).encode()
    deadlines: list[Any] = []
    real_init = exchange_client._Deadline.__init__

    def recording_init(self: Any, seconds: float) -> None:
        real_init(self, seconds)
        deadlines.append(self)

    armed_while_reading: list[bool] = []
    real_refusal = exchange_client._http_refusal

    def recording_refusal(exc: Any, token: str, deadline_at: float) -> dict[str, Any]:
        armed_while_reading.append(deadlines[-1]._armed)
        return real_refusal(exc, token, deadline_at)

    monkeypatch.setattr(exchange_client._Deadline, "__init__", recording_init)
    monkeypatch.setattr(exchange_client, "_http_refusal", recording_refusal)
    reply = exchange_client.confirm_fix(repo, "7", "not_observed")
    assert reply == {
        "ok": False,
        "error": "exchange_http_404",
        "detail": "not_found: no such problem",
    }
    assert armed_while_reading == [True]
    assert [deadline._armed for deadline in deadlines] == [False], "disarmed once read"


def test_a_reply_nested_too_deep_is_refused_by_name(fake: Fake, repo: Path) -> None:
    _configure(repo, fake.url, "t" * 32, hub_id=HUB_ID)
    # Python 3.14 bounds the C stack in bytes, not levels: 100 000 levels parse on Linux.
    fake.body = b"[" * 1_000_000
    for reply in _all_operations(repo):
        assert reply == {"ok": False, "error": "exchange_reply_invalid", "detail": "json_too_deep"}
    assert not exchange_client.inbox_dir(repo).exists()


def test_pull_passes_the_server_truncated_flag_through(fake: Fake, repo: Path) -> None:
    _configure(repo, fake.url, "t" * 32, hub_id=HUB_ID)
    fake.body = json.dumps({"problems": [{"id": 7, "title": "seen"}], "truncated": True}).encode()
    assert exchange_client.pull_problems(repo) == {
        "ok": True,
        "pulled": 1,
        "new": 1,
        "flagged": 0,
        "rejected": 0,
        "rejected_reasons": {},
        "truncated": True,
        "inbox_dir": INBOX_RELATIVE,
    }
    for shape in ({"problems": []}, {"problems": [], "truncated": "yes"}):
        fake.body = json.dumps(shape).encode()
        reply = exchange_client.pull_problems(repo)
        assert reply == {
            "ok": False,
            "error": "exchange_reply_invalid",
            "detail": "truncated_not_a_bool",
        }


# --------------------------------------------------------------------------- MCP tools


def _verified_manager_route(root: Path) -> dict[str, Any]:
    """What core.manager_bootstrap answers a verified manager bound to ``root``: the route
    tests/test_hub_mail.py builds for the hub mail tools, whose gate these tools share."""

    return {
        "ok": True,
        "role": "manager",
        "repo": str(root),
        "manager_route": {"provider": "codex", "thread_id": "00000000-0000-4000-8000-000000000001"},
    }


@pytest.fixture
def manager_server(repo: Path, monkeypatch: pytest.MonkeyPatch) -> Any:
    """The MCP server module with its manager write gate open for ``repo``: a verified
    manager route bound to it, the write gate open, no Manager Chat seat. core.repo_root
    names another directory, so only the verified route can name ``repo``."""

    from aiworkhub import server

    monkeypatch.setattr(server.core, "manager_bootstrap", lambda: _verified_manager_route(repo))
    monkeypatch.setattr(server.core, "writes_allowed", lambda: True)
    monkeypatch.setattr(server.core, "_manager_chat_seat_identity", lambda: None)
    monkeypatch.setattr(server.core, "repo_root", lambda: repo.parent / "ambient-repo")
    return server


def test_manager_tools_are_thin_wrappers_that_stay_off_without_a_config(
    manager_server: Any, no_socket: list
) -> None:
    assert manager_server.aiworkhub_manager_exchange_push(_report()) == OFF
    assert manager_server.aiworkhub_manager_exchange_pull() == OFF
    assert manager_server.aiworkhub_manager_exchange_confirm("1", "confirmed_fixed") == OFF
    assert no_socket == []


# Each manager tool, the exchange_client operation it wraps, and one call of the tool.
EXCHANGE_TOOL_CALLS = [
    ("aiworkhub_manager_exchange_push", "push_report", lambda tool: tool(_report())),
    ("aiworkhub_manager_exchange_pull", "pull_problems", lambda tool: tool("new")),
    ("aiworkhub_manager_exchange_confirm", "confirm_fix", lambda tool: tool("1", "not_observed")),
]


@pytest.mark.parametrize(
    ("tool_name", "operation", "call"),
    EXCHANGE_TOOL_CALLS,
    ids=[name for name, _, _ in EXCHANGE_TOOL_CALLS],
)
def test_each_manager_tool_needs_the_write_gate_and_the_verified_manager(
    manager_server: Any,
    repo: Path,
    no_socket: list,
    monkeypatch: pytest.MonkeyPatch,
    tool_name: str,
    operation: str,
    call: Any,
) -> None:
    """The hub mail write tools' gate, shared: refused while the write gate is closed,
    without the verified manager route (or its session identity) and from a Manager Chat
    seat; the operation runs on the route's repository, never core.repo_root()."""

    core = manager_server.core
    roots: list[Path] = []

    def recorder(root: Path, *args: Any) -> dict[str, Any]:
        roots.append(root)
        return {"ok": True, "recorded": operation}

    monkeypatch.setattr(exchange_client, operation, recorder)
    tool = getattr(manager_server, tool_name)
    assert call(tool) == {"ok": True, "recorded": operation}
    assert roots == [repo.resolve()], "the verified route's repository, not the ambient one"

    replies: list[tuple[dict[str, Any], dict[str, Any]]] = []
    monkeypatch.setattr(core, "writes_allowed", lambda: False)
    closed = {"ok": False, "error": "write_gate_closed", "surface": "manager_mcp"}
    replies.append((call(tool), closed))
    monkeypatch.setattr(core, "writes_allowed", lambda: True)
    unverified = {"ok": True, "role": "worker_or_unverified_client", "manager_route": {}}
    monkeypatch.setattr(core, "manager_bootstrap", lambda: unverified)
    replies.append((call(tool), {"ok": False, "error": "verified_manager_identity_required"}))
    sessionless = {**_verified_manager_route(repo), "manager_route": {"provider": "codex"}}
    monkeypatch.setattr(core, "manager_bootstrap", lambda: sessionless)
    replies.append((call(tool), {"ok": False, "error": "manager_session_identity_missing"}))
    monkeypatch.setattr(core, "manager_bootstrap", lambda: _verified_manager_route(repo))
    monkeypatch.setattr(core, "_manager_chat_seat_identity", lambda: {"provider": "codex"})
    replies.append((call(tool), {"ok": False, "error": "exchange_write_off_seat"}))
    for reply, expected in replies:
        assert reply == expected
    assert roots == [repo.resolve()], "no refused call reached exchange_client"
    assert no_socket == []


# --------------------------------------------------------------------------- status (RM-70)


def _status_fake(monkeypatch: pytest.MonkeyPatch, problems: list[Any], status_reply: dict[str, Any]) -> list:
    """Replace the one transport: record every call, answer GET /problems with ``problems``,
    every POST .../status with ``status_reply`` and everything else with an empty ok."""

    calls: list[tuple[str, str, Any]] = []

    def fake_request(config: Any, method: str, path: str, payload: Any = None) -> dict[str, Any]:
        calls.append((method, path, payload))
        if method == "GET":
            return {"ok": True, "body": {"problems": problems, "truncated": False}}
        if path.endswith("/status"):
            return status_reply
        return {"ok": True, "body": {}}

    monkeypatch.setattr(exchange_client, "_request", fake_request)
    return calls


def _status_posts(calls: list) -> list[tuple[str, Any]]:
    return [(path, payload) for method, path, payload in calls if path.endswith("/status")]


def test_reportable_statuses_are_a_subset_of_the_servers_vocabulary() -> None:
    assert set(exchange_client.REPORTABLE_STATUSES) <= set(exchange_client.PROBLEM_STATUSES)
    assert exchange_client.REPORTABLE_STATUSES == ("pulled", "converted", "rejected")


def test_exchange_problem_id_of_reads_only_a_valid_string_id() -> None:
    key = exchange_client.EXCHANGE_PROBLEM_KEY
    assert exchange_client.exchange_problem_id_of({"provenance": {key: "42"}}) == "42"
    assert exchange_client.exchange_problem_id_of({key: "ab-1"}) == "ab-1"
    for bad in ({}, {"provenance": {}}, {"provenance": {key: 42}}, {"provenance": {key: "../x"}},
                {"provenance": {key: True}}, {"provenance": "x"}, None, "x"):
        assert exchange_client.exchange_problem_id_of(bad) is None


def test_report_status_is_stored_by_the_real_server(
    live: Live, tmp_path: Path, owner_only_acl_blocked: bool
) -> None:
    hub = _new_repo(tmp_path, "hub")
    _configure(hub, live.url, live.token, hub_id=_fresh_hub_id())
    problem_id = exchange_client.push_report(hub, _report())["problem_id"]

    assert exchange_client.report_status(hub, problem_id, "converted") == {
        "ok": True,
        "problem_id": problem_id,
        "status": "converted",
    }
    assert exchange_client.pull_problems(hub, status="converted")["pulled"] == 1
    assert exchange_client.report_status(hub, problem_id, "rejected")["ok"] is True
    assert exchange_client.pull_problems(hub, status="converted")["pulled"] == 0
    assert exchange_client.pull_problems(hub, status="rejected")["pulled"] == 1

    for bad_status in ("fixed", "new", "done", "", None):
        assert exchange_client.report_status(hub, problem_id, bad_status)["error"] == (
            "exchange_status_invalid"
        )
    assert exchange_client.report_status(hub, "../x", "pulled")["error"] == (
        "exchange_problem_id_invalid"
    )
    refused = exchange_client.report_status(hub, "9999", "pulled")  # the server's 404
    assert refused["ok"] is False and isinstance(refused["error"], str)
    if owner_only_acl_blocked:
        pytest.skip(OWNER_ONLY_LANE_SKIP_REASON)
    status_file = exchange_client.config_path(hub).parent / "sync_status.json"
    assert json.loads(status_file.read_text(encoding="utf-8"))["status_error"] == refused["error"]


def test_pull_marks_each_new_problem_pulled_and_only_those(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(exchange_client, "_developer_hub", lambda root: True)
    _configure(repo, "http://exchange-host:9", "t" * 32, hub_id=HUB_ID)
    problems: list[Any] = [
        {"id": 1, "title": "a", "status": "new"},
        {"id": 2, "title": "b", "status": "fixed"},
        {"id": "x/y", "title": "hostile", "status": "new"},
        {"id": 3, "title": "c", "status": "new"},
    ]
    calls = _status_fake(monkeypatch, problems, {"ok": True, "body": {}})
    reply = exchange_client.pull_problems(repo)
    assert reply["ok"] is True and reply["pulled"] == 3 and "status_error" not in reply
    assert _status_posts(calls) == [
        ("/problems/1/status", {"status": "pulled"}),
        ("/problems/3/status", {"status": "pulled"}),
    ]


def test_unreachable_hub_never_fails_pull_and_is_named_in_sync_status(
    repo: Path, monkeypatch: pytest.MonkeyPatch, owner_only_acl_blocked: bool
) -> None:
    monkeypatch.setattr(exchange_client, "_developer_hub", lambda root: True)
    _configure(repo, "http://exchange-host:9", "t" * 32, hub_id=HUB_ID)
    problems: list[Any] = [{"id": n, "title": "t", "status": "new"} for n in (1, 2, 3)]
    calls = _status_fake(
        monkeypatch, problems, {"ok": False, "error": "exchange_unreachable", "detail": "secret"}
    )
    reply = exchange_client.pull_problems(repo)
    assert reply["ok"] is True and reply["pulled"] == 3
    assert reply["status_error"] == "exchange_unreachable"
    assert len(_status_posts(calls)) == 1, "a dead hub ends the marking after one attempt"

    synced = exchange_client.sync(repo)
    assert synced["ok"] is True and synced["status_error"] == "exchange_unreachable"
    if owner_only_acl_blocked:
        pytest.skip(OWNER_ONLY_LANE_SKIP_REASON)
    status_file = exchange_client.config_path(repo).parent / "sync_status.json"
    text = status_file.read_text(encoding="utf-8")
    recorded = json.loads(text)
    assert recorded["ok"] is True and recorded["status_error"] == "exchange_unreachable"
    assert "secret" not in text and "t" * 32 not in text


def test_a_server_refusal_of_one_status_does_not_stop_the_others(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(exchange_client, "_developer_hub", lambda root: True)
    _configure(repo, "http://exchange-host:9", "t" * 32, hub_id=HUB_ID)
    problems: list[Any] = [{"id": n, "title": "t", "status": "new"} for n in (1, 2)]
    calls = _status_fake(monkeypatch, problems, {"ok": False, "error": "exchange_http_404"})
    reply = exchange_client.pull_problems(repo)
    assert reply["ok"] is True and reply["status_error"] == "exchange_http_404"
    assert len(_status_posts(calls)) == 2


def test_report_status_never_raises_and_records_the_failure_by_name(
    repo: Path, monkeypatch: pytest.MonkeyPatch, owner_only_acl_blocked: bool
) -> None:
    _configure(repo, "http://exchange-host:9", "t" * 32, hub_id=HUB_ID)
    status_file = exchange_client.config_path(repo).parent / "sync_status.json"
    status_file.write_text(json.dumps({"ok": True, "pulled": 4}), encoding="utf-8")
    _status_fake(monkeypatch, [], {"ok": False, "error": "exchange_timeout"})
    reply = exchange_client.report_status(repo, "7", "converted")
    assert reply == {"ok": False, "error": "exchange_timeout"}

    def exploding(*args: Any, **kwargs: Any) -> Any:
        raise RuntimeError("boom with a token-looking " + "t" * 32)

    monkeypatch.setattr(exchange_client, "_request", exploding)
    reply = exchange_client.report_status(repo, "7", "rejected")
    assert reply == {"ok": False, "error": "exchange_status_failed", "detail": "RuntimeError"}
    assert "t" * 32 not in json.dumps(reply)

    if owner_only_acl_blocked:
        pytest.skip(OWNER_ONLY_LANE_SKIP_REASON)
    recorded = json.loads(status_file.read_text(encoding="utf-8"))
    assert recorded["pulled"] == 4, "the last sync outcome is kept"
    assert recorded["status_error"] == "exchange_status_failed"


def test_report_status_with_an_empty_url_sends_nothing_and_writes_nothing(
    repo: Path, no_socket: list, monkeypatch: pytest.MonkeyPatch
) -> None:
    _configure(repo, "", "t" * 32, hub_id=HUB_ID)
    calls = _status_fake(monkeypatch, [], {"ok": True, "body": {}})
    before = sorted(path.name for path in tmp_files(repo))
    for status in exchange_client.REPORTABLE_STATUSES:
        assert exchange_client.report_status(repo, "7", status) == OFF
    assert calls == [] and no_socket == []
    assert sorted(path.name for path in tmp_files(repo)) == before


def tmp_files(root: Path) -> list[Path]:
    return [path for path in root.rglob("*") if path.is_file()]


@pytest.fixture
def status_calls(monkeypatch: pytest.MonkeyPatch) -> list[tuple[Path, str, str]]:
    calls: list[tuple[Path, str, str]] = []

    def recorder(root: Any, problem_id: str, status: str) -> dict[str, Any]:
        calls.append((Path(root), problem_id, status))
        return {"ok": True}

    monkeypatch.setattr(exchange_client, "report_status", recorder)
    return calls


def _add_needfix(root: Path, provenance: dict[str, Any] | None, **extra: Any) -> str:
    from aiworkhub import needfix_store

    row = needfix_store.add_needfix(
        root,
        title="from the exchange inbox",
        description="a problem another hub reported",
        provenance=provenance,
        **extra,
    )
    return row["id"]


def test_rejecting_a_needfix_from_an_inbox_row_reports_rejected(
    tmp_path: Path, status_calls: list
) -> None:
    from aiworkhub import needfix_store

    root = _new_repo(tmp_path, "store")
    key = exchange_client.EXCHANGE_PROBLEM_KEY
    needfix_id = _add_needfix(root, {key: "42"})
    needfix_store.reject_needfix(root, needfix_id, reason="not ours")
    assert status_calls == [(root, "42", "rejected")]

    # A NeedFix without the exchange key in its provenance reports nothing.
    other = needfix_store.add_needfix(root, title="plain", description="no origin")["id"]
    needfix_store.reject_needfix(root, other, reason="no")
    assert len(status_calls) == 1


def test_reject_and_convert_survive_an_unreachable_hub(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, owner_only_acl_blocked: bool
) -> None:
    from aiworkhub import needfix_store

    root = _new_repo(tmp_path, "store")
    _configure(root, "http://exchange-host:9", "t" * 32, hub_id=HUB_ID)
    calls = _status_fake(monkeypatch, [], {"ok": False, "error": "exchange_unreachable"})
    key = exchange_client.EXCHANGE_PROBLEM_KEY
    needfix_id = _add_needfix(root, {key: "42"})
    result = needfix_store.reject_needfix(root, needfix_id, reason="not ours")
    assert result["status"] == "rejected"
    assert _status_posts(calls) == [("/problems/42/status", {"status": "rejected"})]
    def exploding(*args: Any, **kwargs: Any) -> Any:
        raise RuntimeError("hub library exploded")

    monkeypatch.setattr(exchange_client, "report_status", exploding)
    second = _add_needfix(root, {key: "43"}, severity="low", scope="second")
    assert needfix_store.reject_needfix(root, second, reason="still fine")["status"] == "rejected"

    if owner_only_acl_blocked:
        pytest.skip(OWNER_ONLY_LANE_SKIP_REASON)
    status_file = exchange_client.config_path(root).parent / "sync_status.json"
    assert json.loads(status_file.read_text(encoding="utf-8"))["status_error"] == (
        "exchange_unreachable"
    )


def test_converting_a_needfix_from_an_inbox_row_reports_converted(
    tmp_path: Path, status_calls: list, monkeypatch: pytest.MonkeyPatch
) -> None:
    from aiworkhub import needfix_store

    root = _new_repo(tmp_path, "store")
    monkeypatch.setattr(needfix_store, "_card_input_refusal_reason", lambda repo, card: None)
    key = exchange_client.EXCHANGE_PROBLEM_KEY
    needfix_id = _add_needfix(root, {key: "42"}, status="accepted")
    receipt = needfix_store.convert_needfix(
        root,
        needfix_id,
        lambda card: {"ok": True, "task_id": "task-nf2958"},
        task_card_builder=lambda snapshot: {"task_id": "task-nf2958"},
    )
    assert receipt["converted_task_id"] == "task-nf2958"
    assert status_calls == [(root, "42", "converted")]


# ------------------------------------------------------------------- hello status counts


OLD_SERVER_REFUSAL = {
    "ok": False,
    "error": "exchange_http_400",
    "detail": "invalid_request: hello has unknown field(s): status",
}


def _hello_posts(monkeypatch: pytest.MonkeyPatch, refuse: Any = None) -> list[dict[str, Any]]:
    """Record every POST /hello body; ``refuse(payload)`` may answer instead of the server."""

    posts: list[dict[str, Any]] = []
    real = exchange_client._request

    def recording(config: Any, method: str, path: str, payload: Any = None) -> dict[str, Any]:
        if path == "/hello":
            posts.append(payload)
            answer = refuse(payload) if refuse is not None else None
            if answer is not None:
                return answer
        return real(config, method, path, payload)

    monkeypatch.setattr(exchange_client, "_request", recording)
    return posts


def _greeting_config(repo: Path, live: Live) -> Any:
    _configure(repo, live.url, live.token, hub_id=_fresh_hub_id())
    config = exchange_client.load_config(repo)
    assert isinstance(config, exchange_client.ExchangeConfig)
    return config


def test_sync_sends_the_counts_and_the_server_shows_them(
    live: Live, repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = _greeting_config(repo, live)
    counts = {"cards_pending": 3, "cards_review": 0, "needfix_open": 12}
    monkeypatch.setattr(exchange_client, "_hello_status", lambda root: dict(counts))
    posts = _hello_posts(monkeypatch)
    assert exchange_client.sync(repo)["ok"] is True
    assert posts == [{"hub_id": config.hub_id, "label": config.label, "version": __version__,
                      "status": counts}]
    [hub] = live.store.list_hubs()["hubs"]
    assert hub["status"] == counts
    monkeypatch.setattr(exchange_client, "_hello_status", lambda root: {"cards_pending": 1})
    assert exchange_client.sync(repo)["ok"] is True
    [hub] = live.store.list_hubs()["hubs"]
    assert hub["status"] == {"cards_pending": 1}, "the next sync replaces the counts"


def test_a_hello_in_front_of_a_report_carries_no_status(
    live: Live, repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _greeting_config(repo, live)
    monkeypatch.setattr(exchange_client, "_hello_status", lambda root: {"cards_pending": 3})
    posts = _hello_posts(monkeypatch)
    assert exchange_client.push_report(repo, _report())["ok"] is True
    assert posts and all("status" not in post for post in posts)


def test_sync_sends_no_status_when_nothing_could_be_read(
    live: Live, repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _greeting_config(repo, live)
    posts = _hello_posts(monkeypatch)
    # A bare temp directory has no canonical task store, NeedFix store or Roadmap store.
    assert exchange_client.sync(repo)["ok"] is True
    assert len(posts) == 1 and "status" not in posts[0]
    assert not (repo / ".aiworkhub" / "runtime" / "needfix").exists()


def test_hello_status_collects_integers_and_leaves_out_what_cannot_be_read(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from aiworkhub import dashboard

    cards = {"pending": 5, "processing": 2, "review": 1, "blocked": 9, "finished": 400}
    monkeypatch.setattr(dashboard, "exact_status_counts", lambda root: dict(cards))
    status = exchange_client._hello_status(repo)
    assert status == {"cards_pending": 5, "cards_processing": 2, "cards_review": 1}
    assert all(type(value) is int for value in status.values())

    def unreadable(root: Any) -> dict[str, int]:
        raise OSError("store is not readable")

    monkeypatch.setattr(dashboard, "exact_status_counts", unreadable)
    assert exchange_client._hello_status(repo) == {}, "an unreadable store leaves its count out"


def test_a_server_that_refuses_status_gets_one_hello_without_it(
    live: Live, repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = _greeting_config(repo, live)
    posts = _hello_posts(
        monkeypatch, lambda payload: OLD_SERVER_REFUSAL if "status" in payload else None
    )
    status = {"cards_pending": 2}
    assert exchange_client._greet(repo, config, force=True, status=status) is None
    assert len(posts) == 2 and posts[0]["status"] == status and "status" not in posts[1]
    [hub] = live.store.list_hubs()["hubs"]
    assert hub["hub_id"] == config.hub_id and hub["status"] is None
    # The downgrade is not remembered: the next sync tries the status again.
    assert exchange_client._greet(repo, config, force=True, status=status) is None
    assert len(posts) == 4 and "status" in posts[2] and "status" not in posts[3]


def test_any_other_refusal_of_a_hello_with_status_is_not_retried(
    live: Live, repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = _greeting_config(repo, live)
    for refusal in (
        {"ok": False, "error": "exchange_http_401", "detail": "unauthorized"},
        {"ok": False, "error": "exchange_http_500", "detail": "invalid_request: x"},
        {"ok": False, "error": "exchange_unreachable", "detail": ""},
    ):
        posts = _hello_posts(monkeypatch, lambda payload, refusal=refusal: refusal)
        assert exchange_client._greet(repo, config, force=True, status={"cards_review": 1}) == refusal
        assert len(posts) == 1 and "status" in posts[0]
    # A refused hello that sent no status is returned as it is, never retried.
    posts = _hello_posts(monkeypatch, lambda payload: OLD_SERVER_REFUSAL)
    assert exchange_client._greet(repo, config, force=True) == OLD_SERVER_REFUSAL
    assert len(posts) == 1
