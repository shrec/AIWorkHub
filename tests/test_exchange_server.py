"""AIWorkHub Exchange server (RM-2026-00070 / RM-2026-00071), driven over loopback only.

The server runs on 127.0.0.1 port 0 in a thread and is exercised through urllib.
http.client is used only where urllib cannot express the request (a declared
oversized Content-Length with no body, or no Content-Length at all). Redirects are
never followed, so every 303 of the browser login is asserted directly.
"""

from __future__ import annotations

import ast
import base64
import contextlib
import functools
import hashlib
import http.client
import importlib.util
import io
import json
import os
import re
import secrets
import socket
import sqlite3
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import datetime, timedelta
from html.parser import HTMLParser
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
MODULE_PATH = REPO_ROOT / "exchange_server" / "aiworkhub_exchange.py"
MODULE_NAME = "aiworkhub_exchange_under_test"


def _load_module() -> Any:
    if MODULE_NAME in sys.modules:
        return sys.modules[MODULE_NAME]
    spec = importlib.util.spec_from_file_location(MODULE_NAME, MODULE_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[MODULE_NAME] = module
    spec.loader.exec_module(module)
    return module


exchange = _load_module()

class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Surface every 303 as an HTTPError so tests see the redirect itself."""

    def redirect_request(self, req: Any, fp: Any, code: int, msg: str, headers: Any,
                         newurl: str) -> None:
        return None


# No proxy handler: a system proxy must never see loopback test traffic.
OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())

OWNER = "owner"
OWNER_PASSWORD = "correct horse battery staple"
# A login runs PBKDF2 with >= 600000 iterations on the server; on a loaded machine that can
# outlast 5 s, so the client waits as long as the server's own socket timeout allows.
CLIENT_TIMEOUT_SECONDS = 30
CSP = "default-src 'none'; style-src 'unsafe-inline'; form-action 'self'; frame-ancestors 'none'"


@functools.cache
def _owner_record() -> dict[str, Any]:
    # One real PBKDF2 record (>= 600000 iterations) per test session, reused by every fixture.
    return exchange.hash_password(OWNER_PASSWORD)


def _basic(user: str, password: str) -> str:
    return "Basic " + base64.b64encode(f"{user}:{password}".encode()).decode("ascii")


@dataclass
class Client:
    host: str
    port: int
    token: str
    server: Any = None
    session: str | None = None

    @property
    def base(self) -> str:
        return f"http://{self.host}:{self.port}"

    def request(
        self,
        method: str,
        path: str,
        payload: Any = None,
        *,
        raw: bytes | None = None,
        auth: str | None = "bearer",
        cookie: str | None = None,
        content_type: str = "application/json",
    ) -> tuple[int, Any, bytes]:
        data = raw if raw is not None else (
            None if payload is None else json.dumps(payload).encode("utf-8")
        )
        req = urllib.request.Request(self.base + path, data=data, method=method)
        if data is not None:
            req.add_header("Content-Type", content_type)
        if auth == "bearer":
            req.add_header("Authorization", f"Bearer {self.token}")
        elif auth is not None:
            req.add_header("Authorization", auth)
        if cookie is not None:
            req.add_header("Cookie", cookie)
        try:
            with OPENER.open(req, timeout=CLIENT_TIMEOUT_SECONDS) as resp:
                return resp.status, resp.headers, resp.read()
        except urllib.error.HTTPError as err:
            with err:
                return err.code, err.headers, err.read()

    def call(self, method: str, path: str, payload: Any = None, *, expect: int = 200) -> Any:
        status, _headers, body = self.request(method, path, payload)
        assert status == expect, body
        return json.loads(body)

    def form(
        self, path: str, fields: dict[str, str], *, cookie: str | None = None
    ) -> tuple[int, Any, bytes]:
        return self.request(
            "POST",
            path,
            raw=urllib.parse.urlencode(fields).encode("ascii"),
            auth=None,
            cookie=cookie,
            content_type="application/x-www-form-urlencoded",
        )

    def login(
        self, username: str = OWNER, password: str = OWNER_PASSWORD
    ) -> tuple[int, Any, bytes]:
        return self.form("/login", {"username": username, "password": password})

    def session_cookie(self) -> str:
        if self.session is None:
            status, headers, body = self.login()
            assert status == 303, body
            self.session = headers["Set-Cookie"].split(";", 1)[0].split("=", 1)[1]
        return f"aiwh_session={self.session}"

    def page(self, path: str = "/") -> str:
        status, headers, body = self.request("GET", path, auth=None, cookie=self.session_cookie())
        assert status == 200, body
        assert headers["Content-Type"].startswith("text/html")
        return body.decode("utf-8")

    def raw_post(self, path: str, headers: list[tuple[str, str]]) -> tuple[int, bytes]:
        conn = http.client.HTTPConnection(self.host, self.port, timeout=CLIENT_TIMEOUT_SECONDS)
        try:
            conn.putrequest("POST", path)
            for name, value in headers:
                conn.putheader(name, value)
            conn.endheaders()
            resp = conn.getresponse()
            return resp.status, resp.read()
        finally:
            conn.close()


@contextlib.contextmanager
def _serve(base: Path, **options: Any) -> Iterator[Client]:
    """A server on 127.0.0.1 port 0 with one owner account, served from a thread."""
    token = "test-" + secrets.token_hex(16)
    data = base / "data"
    data.mkdir(parents=True, exist_ok=True)
    (data / "users.json").write_text(json.dumps({OWNER: _owner_record()}), encoding="utf-8")
    server = exchange.build_server("127.0.0.1", 0, data, token, **options)
    thread = threading.Thread(
        target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True
    )
    thread.start()
    try:
        host, port = server.server_address[:2]
        yield Client(host, port, token, server)
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


@pytest.fixture
def client(tmp_path: Path) -> Iterator[Client]:
    with _serve(tmp_path) as served:
        yield served


def sig(label: str) -> str:
    return hashlib.sha256(f"tool-x|failure-class|trigger-{label}".encode()).hexdigest()


def report(hub: str, signature: str, **overrides: Any) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "hub_id": hub,
        "signature": signature,
        "title": f"problem {signature[:6]}",
        "tool": "tool-x",
        "kind": "failure-class",
        "severity": "high",
        "aiworkhub_version": "1.0.0",
        "conditions": {"os": "linux"},
        "measured": {
            "occurrences": 2,
            "window_seconds": 3600,
            "lost_seconds": 10,
            "lost_tokens": 100,
        },
        "opinion": "",
        "related_signatures": [],
    }
    payload.update(overrides)
    return payload


def unmeasured(hub: str, signature: str, **overrides: Any) -> dict[str, Any]:
    payload = report(hub, signature, **overrides)
    del payload["measured"]
    payload["unmeasured"] = True
    return payload


def measured(lost_seconds: float, lost_tokens: int) -> dict[str, Any]:
    return {
        "occurrences": 1,
        "window_seconds": 60,
        "lost_seconds": lost_seconds,
        "lost_tokens": lost_tokens,
    }


def row_with(page: str, text: str) -> str:
    # One problem or hub card of the dashboard; neither nests another list item.
    cards = re.findall(r'<li class="(?:problem|hub)[ "].*?</li>', page, re.S)
    rows = [row for row in cards if text in row]
    assert len(rows) == 1, f"expected one row containing {text!r}"
    return rows[0]


# --------------------------------------------------------------------------- standalone


def test_module_is_standalone_stdlib_only() -> None:
    tree = ast.parse(MODULE_PATH.read_text(encoding="utf-8"))
    modules: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            modules.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            assert node.level == 0 and node.module
            modules.add(node.module)
    roots = {name.split(".")[0] for name in modules} - {"__future__"}
    assert roots and roots <= set(sys.stdlib_module_names), roots - set(sys.stdlib_module_names)
    assert not any(name.startswith("aiworkhub") for name in modules)
    assert not roots & {"subprocess", "ctypes", "multiprocessing", "socket", "ssl"}
    assert not modules & {"urllib.request", "http.client"}
    called = {
        node.func.id
        for node in ast.walk(tree)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
    }
    assert not called & {"eval", "exec", "compile", "__import__"}


def test_not_shipped_by_package_or_vsix_and_data_is_gitignored() -> None:
    assert not MODULE_PATH.is_relative_to(REPO_ROOT / "src")
    assert "exchange_server" not in (REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8")
    vsix = (REPO_ROOT / "vscode-extension" / "test" / "package-vsix.js").read_text(
        encoding="utf-8"
    )
    assert "exchange_server" not in vsix
    ignored = (REPO_ROOT / ".gitignore").read_text(encoding="utf-8").splitlines()
    assert "/exchange_server/data/" in ignored


def test_refuses_to_start_without_token(tmp_path: Path, capsys: pytest.CaptureFixture) -> None:
    data = tmp_path / "data"
    empty = tmp_path / "empty"
    empty.write_text("", encoding="utf-8")
    blank = tmp_path / "blank"
    blank.write_text("  \n", encoding="utf-8")
    short = tmp_path / "short"
    short.write_text("abc", encoding="utf-8")
    for token_file in (tmp_path / "missing", empty, blank, short):
        argv = ["--port", "0", "--data", str(data), "--token-file", str(token_file)]
        assert exchange.main(argv) == 2
    assert "refusing to start" in capsys.readouterr().err
    assert not data.exists(), "refused before opening storage or binding"
    with pytest.raises(SystemExit):
        exchange.main(["--port", "0", "--data", str(data)])
    with pytest.raises(exchange.TokenError):
        exchange.build_server("127.0.0.1", 0, data, "")
    assert not data.exists()


def test_binds_loopback_by_default() -> None:
    assert exchange.parse_args(["--token-file", "unused"]).host == "127.0.0.1"


# --------------------------------------------------------------------------- merge and rank


def test_same_signature_merges_other_signature_separates(client: Client) -> None:
    first_sig, other_sig = sig("one"), sig("two")
    first = client.call("POST", "/api/v1/reports", report("hub-a", first_sig, title="first"))
    assert first["merged"] is False
    second = client.call(
        "POST", "/api/v1/reports", report("hub-b", first_sig, title="other wording")
    )
    assert second == {"problem_id": first["problem_id"], "merged": True}
    third = client.call("POST", "/api/v1/reports", report("hub-a", other_sig))
    assert third["merged"] is False and third["problem_id"] != first["problem_id"]

    listed = client.call("GET", "/api/v1/problems")["problems"]
    assert len(listed) == 2
    by_sig = {problem["signature"]: problem for problem in listed}
    merged = by_sig[first_sig]
    assert merged["evidence_count"] == 2 and merged["hub_count"] == 2
    assert merged["title"] == "first" and merged["status"] == "new"
    assert by_sig[other_sig]["evidence_count"] == 1


def test_ranking_sums_only_measured_reports(client: Client) -> None:
    big, mixed, small, none = sig("big"), sig("mixed"), sig("small"), sig("none")
    posts = [
        report("hub-a", small, title="small cost", measured=measured(10, 100),
               opinion="rewrite everything " * 200),
        report("hub-a", big, title="big cost", measured=measured(60, 50)),
        report("hub-b", big, title="big cost", measured=measured(50.5, 50)),
        report("hub-a", mixed, title="mixed cost", measured=measured(30, 1000)),
        unmeasured("hub-b", mixed, title="mixed cost"),
        unmeasured("hub-a", none, title="never measured"),
        unmeasured("hub-b", none, title="never measured"),
    ]
    for payload in posts:
        client.call("POST", "/api/v1/reports", payload)

    listed = client.call("GET", "/api/v1/problems")["problems"]
    assert [problem["signature"] for problem in listed] == [big, mixed, small, none]
    by_sig = {problem["signature"]: problem for problem in listed}
    assert by_sig[big]["lost_seconds"] == 110.5 and by_sig[big]["lost_tokens"] == 100
    assert by_sig[mixed]["lost_seconds"] == 30 and by_sig[mixed]["lost_tokens"] == 1000
    assert by_sig[mixed]["unmeasured_count"] == 1 and by_sig[mixed]["evidence_count"] == 2
    assert by_sig[none]["lost_seconds"] is None and by_sig[none]["lost_tokens"] is None
    assert by_sig[none]["measured_count"] == 0 and by_sig[none]["unmeasured_count"] == 2

    page = client.page()
    never = row_with(page, "never measured")
    assert "Not measured" in never and "0 s" not in never
    big_row = row_with(page, "big cost")
    assert "<strong>1 min 50 s</strong>" in big_row and "100 tokens" in big_row
    mixed_row = row_with(page, "mixed cost")
    assert "<strong>30 s</strong>" in mixed_row and "1k tokens" in mixed_row
    assert "+1 not measured" in mixed_row


def test_hello_upserts_hub_and_page_lists_it(client: Client) -> None:
    client.call("POST", "/api/v1/hello", {"hub_id": "hub-a", "label": "Hub A", "version": "1.0.0"})
    client.call("POST", "/api/v1/hello", {"hub_id": "hub-a", "label": "Hub A2", "version": "1.1.0"})
    hubs = client.call("GET", "/api/v1/hubs")["hubs"]
    assert len(hubs) == 1
    assert hubs[0]["label"] == "Hub A2" and hubs[0]["version"] == "1.1.0"
    hub_row = row_with(client.page(), "Hub A2")
    assert "hub-a" in hub_row and "1.1.0" in hub_row


# --------------------------------------------------------------------------- status and confirm


def test_status_and_per_hub_confirmations_are_stored_and_shown(client: Client) -> None:
    problem_id = client.call("POST", "/api/v1/reports", report("hub-a", sig("fix")))["problem_id"]
    base = f"/api/v1/problems/{problem_id}"
    # 'fixed' needs a confirmed_fixed at or after the fix version, so confirm first.
    client.call(
        "POST",
        f"{base}/confirmations",
        {"hub_id": "hub-a", "version": "1.2.0", "verdict": "confirmed_fixed"},
    )
    changed = client.call(
        "POST", f"{base}/status", {"status": "fixed", "fixed_in_version": "1.2.0"}
    )
    assert changed == {"problem_id": problem_id, "status": "fixed", "fixed_in_version": "1.2.0"}

    for hub, version, verdict in (
        ("hub-b", "1.2.0", "confirmed_fixed"),
        ("hub-a", "1.3.0", "not_observed"),
    ):
        client.call(
            "POST", f"{base}/confirmations", {"hub_id": hub, "version": version, "verdict": verdict}
        )

    fixed = client.call("GET", "/api/v1/problems?status=fixed")["problems"]
    assert len(fixed) == 1
    problem = fixed[0]
    assert problem["fixed_in_version"] == "1.2.0"
    assert problem["confirmations"] == {
        "confirmed_fixed": 2,
        "still_present": 0,
        "not_observed": 1,
    }
    assert [(c["hub_id"], c["version"], c["verdict"]) for c in problem["confirmation_details"]] == [
        ("hub-a", "1.2.0", "confirmed_fixed"),
        ("hub-a", "1.3.0", "not_observed"),
        ("hub-b", "1.2.0", "confirmed_fixed"),
    ]
    assert client.call("GET", "/api/v1/problems?status=new")["problems"] == []

    # A fixed problem leaves the dashboard; its own page keeps the evidence.
    assert f"problem {sig('fix')[:6]}" not in client.page()
    detail_page = client.page(f"/problems/{problem_id}")
    assert "Fixed in 1.2.0" in detail_page
    for text in (
        '<li class="ok"><b>Works</b> hub-a <span class="ver">1.2.0</span></li>',
        '<li class="ok"><b>Works</b> hub-b <span class="ver">1.2.0</span></li>',
        '<li class="na"><b>Not seen</b> hub-a <span class="ver">1.3.0</span></li>',
    ):
        assert text in detail_page

    reopened = client.call("POST", f"{base}/status", {"status": "pulled"})
    assert reopened["fixed_in_version"] is None


def test_status_and_confirmation_refusals(client: Client) -> None:
    problem_id = client.call("POST", "/api/v1/reports", report("hub-a", sig("x")))["problem_id"]
    base = f"/api/v1/problems/{problem_id}"
    bad = [
        (f"{base}/status", {"status": "done"}),
        (f"{base}/status", {"status": "new", "fixed_in_version": "1.0.0"}),
        (f"{base}/status", {"status": "fixed", "extra": 1}),
        (f"{base}/confirmations", {"hub_id": "hub-a", "version": "1.0.0", "verdict": "maybe"}),
        (f"{base}/confirmations", {"hub_id": "hub-a", "version": 1, "verdict": "not_observed"}),
    ]
    for path, payload in bad:
        status, _headers, body = client.request("POST", path, payload)
        assert status == 400, (path, payload, body)
        assert json.loads(body)["reason"]
    for path in ("/api/v1/problems/999/status", "/api/v1/problems/abc/status"):
        assert client.request("POST", path, {"status": "fixed"})[0] == 404
    confirm = {"hub_id": "hub-a", "version": "1.0.0", "verdict": "confirmed_fixed"}
    assert client.request("POST", "/api/v1/problems/999/confirmations", confirm)[0] == 404
    assert client.request("GET", "/api/v1/problems?status=bogus")[0] == 400


# --------------------------------------------------------------------------- evidence based fix


def _confirm(client: Client, problem_id: int, hub: str, version: str, verdict: str) -> None:
    client.call(
        "POST",
        f"/api/v1/problems/{problem_id}/confirmations",
        {"hub_id": hub, "version": version, "verdict": verdict},
    )


def _set_fixed(client: Client, problem_id: int, version: str | None) -> tuple[int, dict[str, Any]]:
    payload: dict[str, Any] = {"status": "fixed"}
    if version is not None:
        payload["fixed_in_version"] = version
    status, _headers, body = client.request(
        "POST", f"/api/v1/problems/{problem_id}/status", payload
    )
    return status, json.loads(body)


def _status_of(client: Client, problem_id: int) -> dict[str, Any]:
    return client.call("GET", f"/api/v1/problems/{problem_id}")["problem"]


def test_fixed_is_refused_without_evidence(client: Client) -> None:
    problem_id = client.call("POST", "/api/v1/reports", report("hub-a", sig("ev")))["problem_id"]
    status, body = _set_fixed(client, problem_id, "1.2.0")
    assert status == 409 and body["error"] == "fix_not_evidenced"
    assert "no confirmed_fixed" in body["reason"] and "1.2.0" in body["reason"]
    status, body = _set_fixed(client, problem_id, None)
    assert status == 409 and "fixed_in_version" in body["reason"]
    status, body = _set_fixed(client, problem_id, "v1.2")
    assert status == 409 and "X.Y.Z" in body["reason"]
    # A confirmation older than the fix version is no evidence; 1.9.0 < 1.10.0 numerically.
    _confirm(client, problem_id, "hub-a", "1.9.0", "confirmed_fixed")
    assert _set_fixed(client, problem_id, "1.10.0")[0] == 409
    # A not_observed or an unparseable confirmed_fixed never counts either.
    _confirm(client, problem_id, "hub-b", "1.10.0", "not_observed")
    _confirm(client, problem_id, "hub-c", "2.0.0-rc1", "confirmed_fixed")
    assert _set_fixed(client, problem_id, "1.10.0")[0] == 409
    assert _status_of(client, problem_id)["status"] == "new"
    _confirm(client, problem_id, "hub-d", "1.10.0", "confirmed_fixed")
    status, body = _set_fixed(client, problem_id, "1.10.0")
    assert status == 200 and body["fixed_in_version"] == "1.10.0"
    assert _status_of(client, problem_id)["status"] == "fixed"


def test_fixed_is_refused_while_a_still_present_blocks_it(client: Client) -> None:
    problem_id = client.call("POST", "/api/v1/reports", report("hub-a", sig("blk")))["problem_id"]
    _confirm(client, problem_id, "hub-a", "1.2.0", "confirmed_fixed")
    _confirm(client, problem_id, "hub-b", "1.3.0", "still_present")
    status, body = _set_fixed(client, problem_id, "1.2.0")
    assert status == 409 and "hub-b" in body["reason"] and "still_present" in body["reason"]
    # The hub later sees it fixed: the same problem, hub and version replaces the verdict.
    _confirm(client, problem_id, "hub-b", "1.3.0", "confirmed_fixed")
    assert _set_fixed(client, problem_id, "1.2.0")[0] == 200


def test_later_still_present_reopens_a_fixed_problem(client: Client) -> None:
    problem_id = client.call("POST", "/api/v1/reports", report("hub-a", sig("reo")))["problem_id"]
    _confirm(client, problem_id, "hub-a", "1.2.0", "confirmed_fixed")
    assert _set_fixed(client, problem_id, "1.2.0")[0] == 200
    # Before the fix version it proves nothing: the problem stays fixed.
    _confirm(client, problem_id, "hub-b", "1.1.0", "still_present")
    assert _status_of(client, problem_id)["status"] == "fixed"
    _confirm(client, problem_id, "hub-b", "1.2.1", "still_present")
    reopened = _status_of(client, problem_id)
    assert reopened["status"] == "new" and reopened["fixed_in_version"] is None
    # Fixing it again is refused until the contradicting verdict is gone.
    assert _set_fixed(client, problem_id, "1.2.0")[0] == 409


# --------------------------------------------------------------------------- detail and versions


HOSTILE = "<script>alert(1)</script>"
HOSTILE_ESCAPED = "&lt;script&gt;alert(1)&lt;/script&gt;"


def test_problem_detail_api_shows_evidence_opinion_and_related(client: Client) -> None:
    other = client.call("POST", "/api/v1/reports", report("hub-a", sig("rel")))["problem_id"]
    first = report(
        "hub-a",
        sig("main"),
        conditions={"os": "linux"},
        opinion="try restarting",
        related_signatures=[sig("rel"), sig("rel"), sig("unknown"), sig("main")],
    )
    problem_id = client.call("POST", "/api/v1/reports", first)["problem_id"]
    client.call(
        "POST",
        "/api/v1/reports",
        unmeasured("hub-b", sig("main"), aiworkhub_version="1.1.0", conditions={"os": "win"}),
    )
    detail = client.call("GET", f"/api/v1/problems/{problem_id}")
    assert detail["problem"]["id"] == problem_id and detail["problem"]["evidence_count"] == 2
    first_case, second_case = detail["evidence_cases"]
    assert first_case["hub_id"] == "hub-a" and first_case["version"] == "1.0.0"
    assert first_case["conditions"] == {"os": "linux"} and first_case["occurrences"] == 2
    assert first_case["cost"] == {"lost_seconds": 10.0, "lost_tokens": 100}
    assert first_case["opinion"] == "try restarting"
    assert second_case["version"] == "1.1.0" and second_case["cost"] is None
    assert second_case["occurrences"] is None
    assert "not evidence" in detail["opinion_note"]
    assert [item["id"] for item in detail["related_problems"]] == [other]
    assert detail["evidence_truncated"] is False and detail["related_truncated"] is False

    assert client.request("GET", "/api/v1/problems/999")[0] == 404
    assert client.request("GET", "/api/v1/problems/abc")[0] == 404
    assert client.request("GET", f"/api/v1/problems/{problem_id}?token=x")[0] == 400
    assert client.request("GET", f"/api/v1/problems/{problem_id}", auth=None)[0] == 401


def test_problem_version_history_groups_reports_per_version(client: Client) -> None:
    signature = sig("vh")
    measured = {"occurrences": 3, "window_seconds": 60, "lost_seconds": 7, "lost_tokens": 70}
    plan = [
        report("h1", signature, aiworkhub_version="0.13.10"),
        report("h2", signature, aiworkhub_version="0.13.9", measured=measured),
        report("h3", signature, aiworkhub_version="0.13.9", measured=measured),
        unmeasured("h4", signature, aiworkhub_version="0.13.8"),
        report("h5", signature, aiworkhub_version="dev-build"),
        unmeasured("h6", signature, aiworkhub_version="0.13.8"),
    ]
    problem_id = 0
    for payload in plan:
        problem_id = client.call("POST", "/api/v1/reports", payload)["problem_id"]
    detail = client.call("GET", f"/api/v1/problems/{problem_id}")
    history = {row["version"]: row for row in detail["version_history"]}
    # 0.13.8 < 0.13.9 < 0.13.10 numerically, then the non-X.Y.Z string.
    assert [row["version"] for row in detail["version_history"]] == [
        "0.13.8",
        "0.13.9",
        "0.13.10",
        "dev-build",
    ]
    assert detail["version_history_truncated"] is False
    assert exchange.MIN_VERSION_OCCURRENCES == 5

    both = history["0.13.9"]
    assert both["reports"] == 2 and both["measured_reports"] == 2
    assert both["unmeasured_reports"] == 0 and both["occurrences"] == 6
    assert both["lost_seconds"] == 14.0 and both["lost_tokens"] == 140
    assert both["sample"] == "sufficient"

    one = history["0.13.10"]
    assert one["reports"] == 1 and one["occurrences"] == 2
    assert one["lost_seconds"] == 10.0 and one["lost_tokens"] == 100
    assert one["sample"] == "insufficient"

    none = history["0.13.8"]
    assert none["reports"] == 2 and none["measured_reports"] == 0
    assert none["unmeasured_reports"] == 2
    assert none["occurrences"] is None and none["lost_seconds"] is None
    assert none["lost_tokens"] is None and none["sample"] == "insufficient"

    # The problem fields stay as they were.
    assert detail["problem"]["evidence_count"] == 6 and detail["problem"]["unmeasured_count"] == 2

    status, _headers, body = client.request(
        "GET", f"/problems/{problem_id}", auth=None, cookie=client.session_cookie()
    )
    assert status == 200
    page = body.decode("utf-8")
    assert "Cost by AIWorkHub version" in page and "dev-build" in page
    # The evidence table lists the versions too: read only the history panel.
    table = page[page.index("Cost by AIWorkHub version") : page.index("Confirmations")]
    rows = {
        found.group(1): found.group(0)
        for found in re.finditer(
            r'<tr><th scope="row"><span class="ver">([^<]+)</span></th>.*?</tr>', table, re.S
        )
    }
    assert list(rows) == ["0.13.8", "0.13.9", "0.13.10", "dev-build"]
    assert rows["0.13.8"].count("Not measured") == 2 and "small sample" in rows["0.13.8"]
    assert 'title="140 tokens">14 s</td>' in rows["0.13.9"] and "6 times" in rows["0.13.9"]
    assert "small sample" not in rows["0.13.9"]
    assert "small sample" in rows["0.13.10"]


def test_problem_version_history_is_bounded_and_keeps_the_newest(
    client: Client, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(exchange, "MAX_VERSION_HISTORY_ROWS", 2)
    signature = sig("vhb")
    problem_id = 0
    for index, version in enumerate(("1.0.0", "1.0.1", "1.0.2", "dev-build")):
        payload = report(f"hb{index}", signature, aiworkhub_version=version)
        problem_id = client.call("POST", "/api/v1/reports", payload)["problem_id"]
    detail = client.call("GET", f"/api/v1/problems/{problem_id}")
    assert [row["version"] for row in detail["version_history"]] == ["1.0.1", "1.0.2"]
    assert detail["version_history_truncated"] is True


def test_problem_detail_page_needs_a_session_and_escapes_values(client: Client) -> None:
    other = client.call(
        "POST", "/api/v1/reports", report("hub-a", sig("rel"), title=f"rel {HOSTILE}")
    )["problem_id"]
    payload = report(
        "hub-a",
        sig("main"),
        title=f"title {HOSTILE}",
        severity='"><img src=x onerror=1>',
        conditions={f"key {HOSTILE}": f"value {HOSTILE}"},
        opinion=f"opinion {HOSTILE}",
        related_signatures=[sig("rel")],
    )
    problem_id = client.call("POST", "/api/v1/reports", payload)["problem_id"]
    path = f"/problems/{problem_id}"
    status, headers, _body = client.request("GET", path, auth=None)
    assert status == 303 and headers["Location"] == "/login"
    # The hub token never opens HTML.
    assert client.request("GET", path)[0] == 303

    cookie = client.session_cookie()
    status, headers, body = client.request("GET", path, auth=None, cookie=cookie)
    assert status == 200 and headers["Content-Security-Policy"] == CSP
    page = body.decode("utf-8")
    assert "<script" not in page and "<img" not in page
    # Title, condition key and value, opinion and the related problem's title.
    assert page.count(HOSTILE_ESCAPED) >= 5
    assert "Suggestions" in page and "not evidence" in page
    assert f'<a href="/problems/{other}">' in page

    for bad in ("/problems/999", "/problems/abc"):
        assert client.request("GET", bad, auth=None, cookie=cookie)[0] == 404
    assert client.request("GET", path + "?x=1", auth=None, cookie=cookie)[0] == 400


def test_versions_view_lists_open_problems_fixed_in_a_newer_version(client: Client) -> None:
    hello = "/api/v1/hello"
    client.call("POST", hello, {"hub_id": "old", "label": f"Old {HOSTILE}", "version": "1.9.0"})
    client.call("POST", hello, {"hub_id": "new", "label": "New hub", "version": "1.10.0"})
    client.call("POST", hello, {"hub_id": "odd", "label": "Odd hub", "version": "dev-build"})
    fixed = client.call(
        "POST",
        "/api/v1/reports",
        report("old", sig("v1"), title=f"fixed {HOSTILE}", aiworkhub_version="1.9.0"),
    )["problem_id"]
    for hub, version in (("new", "1.10.0"), ("odd", "dev-build")):
        client.call("POST", "/api/v1/reports", report(hub, sig("v1"), aiworkhub_version=version))
    still_open = client.call(
        "POST", "/api/v1/reports", report("old", sig("v2"), aiworkhub_version="1.9.0")
    )["problem_id"]
    _confirm(client, fixed, "new", "1.10.0", "confirmed_fixed")
    assert _set_fixed(client, fixed, "1.10.0")[0] == 200

    view = client.call("GET", "/api/v1/versions")
    hubs = {hub["hub_id"]: hub for hub in view["hubs"]}
    # 1.9.0 < 1.10.0 as a tuple, although "1.9.0" > "1.10.0" as a string.
    assert [item["id"] for item in hubs["old"]["problems"]] == [fixed]
    assert hubs["old"]["problems"][0]["fixed_in_version"] == "1.10.0"
    assert hubs["new"]["problems"] == [] and hubs["new"]["comparable"] is True
    assert hubs["odd"]["problems"] == [] and hubs["odd"]["comparable"] is False
    assert still_open not in [item["id"] for hub in view["hubs"] for item in hub["problems"]]
    assert view["truncated"] is False
    assert client.request("GET", "/api/v1/versions", auth=None)[0] == 401
    assert client.request("GET", "/api/v1/versions?x=1")[0] == 400

    assert client.request("GET", "/versions", auth=None)[0] == 303
    status, headers, body = client.request(
        "GET", "/versions", auth=None, cookie=client.session_cookie()
    )
    assert status == 200 and headers["Content-Security-Policy"] == CSP
    page = body.decode("utf-8")
    assert "<script" not in page and page.count(HOSTILE_ESCAPED) >= 2
    assert f'<a href="/problems/{fixed}">' in page and "Fixed by an update" in page
    assert "cannot compare" in page


# --------------------------------------------------------------------------- security


def test_token_required_on_api(client: Client) -> None:
    wrong = [
        None,
        "Bearer wrong-token-value-0000",
        f"Bearer {client.token}x",
        f"bearer{client.token}",
        _basic("anyone", "wrong-password"),
        _basic("anyone", client.token + "x"),
        _basic("anyone", client.token),  # HTTP Basic is no longer accepted at all
        "Basic " + base64.b64encode(client.token.encode()).decode("ascii"),  # no colon
        "Basic not-base64!",
    ]
    for path in ("/api/v1/problems", "/api/v1/hubs"):
        for auth in wrong:
            status, headers, _body = client.request("GET", path, auth=auth)
            assert status == 401, (path, auth)
            # A Bearer challenge: a Basic one would pop up a browser login dialog.
            assert headers["WWW-Authenticate"].startswith("Bearer realm=")
    status, _headers, _body = client.request(
        "POST", "/api/v1/hello", {"hub_id": "hub-a", "label": "a", "version": "1.0.0"}, auth=None
    )
    assert status == 401
    assert client.call("GET", "/api/v1/hubs")["hubs"] == []


def test_token_in_query_string_is_not_accepted(client: Client) -> None:
    for path in (
        f"/api/v1/problems?token={client.token}",
        f"/api/v1/problems?access_token={client.token}",
    ):
        assert client.request("GET", path, auth=None)[0] == 401
    status, headers, _body = client.request("GET", f"/?token={client.token}", auth=None)
    assert status == 303 and headers["Location"] == "/login"
    # Even beside a valid header or session the query-string token is refused, not ignored.
    assert client.request("GET", f"/api/v1/problems?token={client.token}")[0] == 400
    cookie = client.session_cookie()
    assert client.request("GET", f"/?token={client.token}", auth=None, cookie=cookie)[0] == 400


def test_basic_auth_no_longer_opens_anything(client: Client) -> None:
    basic = _basic("anyone", client.token)
    for path in ("/api/v1/problems", "/api/v1/hubs"):
        status, headers, _body = client.request("GET", path, auth=basic)
        assert status == 401 and "Basic" not in headers["WWW-Authenticate"]
    status, headers, _body = client.request("GET", "/", auth=basic)
    assert status == 303 and headers["Location"] == "/login"
    assert "WWW-Authenticate" not in headers


def test_rendered_values_are_escaped(client: Client) -> None:
    client.call("POST", "/api/v1/hello", {
        "hub_id": "hub-a", "label": "<img src=x onerror=alert(1)>", "version": "1.0.0",
    })
    client.call("POST", "/api/v1/reports", report(
        "hub-a", sig("xss"), title="<script>alert(1)</script>", tool='tool"><b>x</b>',
    ))
    page = client.page()
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in page
    assert "&lt;img src=x onerror=alert(1)&gt;" in page
    assert "tool&quot;&gt;&lt;b&gt;x&lt;/b&gt;" in page
    # The design itself uses <b> and <i>; only the injected markup must stay out.
    assert "<script" not in page.lower() and "<img" not in page and "<b>x</b>" not in page


def test_oversized_and_unsized_bodies_are_refused(client: Client) -> None:
    auth = ("Authorization", f"Bearer {client.token}")
    oversized = str(exchange.MAX_BODY_BYTES + 1)
    status, body = client.raw_post("/api/v1/reports", [auth, ("Content-Length", oversized)])
    assert status == 413
    assert json.loads(body)["error"] == "payload_too_large"
    status, body = client.raw_post("/api/v1/reports", [auth])
    assert status == 411
    # Exactly at the cap is read and validated, not refused for size.
    at_cap = b" " * (exchange.MAX_BODY_BYTES - 2) + b"{}"
    status, _headers, body = client.request("POST", "/api/v1/hello", raw=at_cap)
    assert status == 400 and "missing field" in json.loads(body)["reason"]


def test_malformed_and_invalid_reports_answer_400(client: Client) -> None:
    good = sig("valid")
    upper = good.upper()
    cases: list[Any] = [
        b"{not json",
        b'{"hub_id": NaN}',
        b"\xff\xfe",
        b"[1, 2]",
        report("hub-a", upper),
        report("hub-a", good[:63]),
        report("hub-a", "g" * 64),
        report("hub-a", good, title=5),
        report("hub-a", good, title=""),
        report("hub-a", good, title="t" * (exchange.MAX_TITLE_CHARS + 1)),
        report("hub-a", good, conditions={"os": 1}),
        report("hub-a", good, conditions=["os"]),
        report("hub-a", good, measured={**measured(1, 1), "lost_tokens": True}),
        report("hub-a", good, measured={**measured(1, 1), "lost_seconds": "10"}),
        report("hub-a", good, measured={**measured(1, 1), "lost_tokens": 1.5}),
        report("hub-a", good, measured={**measured(1, 1), "lost_seconds": -1}),
        report("hub-a", good, measured={"occurrences": 1}),
        report("hub-a", good, unmeasured=True),
        {k: v for k, v in report("hub-a", good).items() if k != "measured"},
        {**unmeasured("hub-a", good), "unmeasured": False},
        report("hub-a", good, extra="field"),
        report("hub-a", good, related_signatures=["nope"]),
        report("hub-a", good, opinion=7),
        report("bad hub id", good),
    ]
    for case in cases:
        raw = case if isinstance(case, bytes) else json.dumps(case).encode("utf-8")
        status, _headers, body = client.request("POST", "/api/v1/reports", raw=raw)
        assert status == 400, (case, body)
        reply = json.loads(body)
        assert reply["error"] == "invalid_request" and reply["reason"]
    # 1e999 parses to float('inf'); a non-finite measured value is refused.
    infinite = json.dumps(report("hub-a", good)).replace('"lost_seconds": 10', '"lost_seconds": 1e999')
    assert "1e999" in infinite
    status, _headers, body = client.request("POST", "/api/v1/reports", raw=infinite.encode())
    assert status == 400 and "finite" in json.loads(body)["reason"]
    assert client.call("GET", "/api/v1/problems")["problems"] == []
    assert client.request("POST", "/api/v1/hello", {"hub_id": "hub-a", "version": "1"})[0] == 400


def test_unknown_routes_answer_404(client: Client) -> None:
    for method, path in (
        ("GET", "/api/v1/nope"),
        ("POST", "/api/v1/nope"),
        ("GET", "/api/v1/hello"),
        ("POST", "/api/v1/problems/1/delete"),
    ):
        payload = {} if method == "POST" else None
        status, _headers, body = client.request(method, path, payload)
        assert status == 404, (method, path)
        assert json.loads(body)["error"] == "not_found"
    # Outside /api/ a login session is the gate; behind it unknown pages answer 404.
    cookie = client.session_cookie()
    for method, path in (("GET", "/index.html"), ("POST", "/"), ("GET", "/logout")):
        payload = {} if method == "POST" else None
        status, _headers, body = client.request(method, path, payload, auth=None, cookie=cookie)
        assert status == 404, (method, path)
        assert json.loads(body)["error"] == "not_found"


def test_other_methods_pass_the_token_gate_then_404(client: Client) -> None:
    for method, path in (("PUT", "/api/v1/reports"), ("DELETE", "/api/v1/problems"),
                         ("PATCH", "/api/v1/hello"), ("OPTIONS", "/api/v1/hubs"),
                         ("HEAD", "/api/v1/hubs")):
        payload = {} if method in ("PUT", "PATCH") else None
        status, headers, _body = client.request(method, path, payload, auth=None)
        assert status == 401, (method, path)
        assert headers["WWW-Authenticate"].startswith("Bearer realm=")
        status, _headers, body = client.request(method, path, payload)
        assert status == 404, (method, path)
        if method != "HEAD":
            assert json.loads(body)["error"] == "not_found"
        else:
            assert body == b""
    cookie = client.session_cookie()
    for method in ("PUT", "DELETE", "OPTIONS", "HEAD"):
        payload = {} if method == "PUT" else None
        status, headers, _body = client.request(method, "/", payload, auth=None)
        assert status == 303 and headers["Location"] == "/login", method
        status, _headers, body = client.request(method, "/", payload, auth=None, cookie=cookie)
        assert status == 404, method
        assert (body == b"") if method == "HEAD" else json.loads(body)["error"] == "not_found"


def test_post_refuses_basic_auth_and_requires_bearer(client: Client) -> None:
    # A browser re-sends cached Basic credentials cross-site, so Basic must never
    # authorize anything (CSRF); the API takes an explicit Bearer header only.
    problem_id = client.call("POST", "/api/v1/reports", report("hub-a", sig("csrf")))["problem_id"]
    status_path = f"/api/v1/problems/{problem_id}/status"
    basic = _basic("anyone", client.token)
    for path, payload in (
        (status_path, {"status": "rejected"}),
        (f"/api/v1/problems/{problem_id}/confirmations",
         {"hub_id": "hub-a", "version": "1.0.0", "verdict": "confirmed_fixed"}),
        ("/api/v1/hello", {"hub_id": "hub-z", "label": "z", "version": "1.0.0"}),
    ):
        status, headers, body = client.request("POST", path, payload, auth=basic)
        assert status == 401, (path, body)
        assert headers["WWW-Authenticate"].startswith("Bearer realm=")
        assert "Bearer" in json.loads(body)["reason"]
    problem = client.call("GET", "/api/v1/problems")["problems"][0]
    assert problem["status"] == "new"
    assert problem["confirmations"]["confirmed_fixed"] == 0
    assert [hub["hub_id"] for hub in client.call("GET", "/api/v1/hubs")["hubs"]] == ["hub-a"]
    # Basic opens no GET either; Bearer still drives the same POST.
    assert client.request("GET", "/api/v1/problems", auth=basic)[0] == 401
    assert client.request("GET", "/", auth=basic)[0] == 303
    assert client.call("POST", status_path, {"status": "rejected"})["status"] == "rejected"


def test_post_requires_json_content_type(client: Client) -> None:
    body = json.dumps({"hub_id": "hub-a", "label": "a", "version": "1.0.0"}).encode("utf-8")

    def post(content_type: str) -> tuple[int, bytes]:
        req = urllib.request.Request(client.base + "/api/v1/hello", data=body, method="POST")
        req.add_header("Authorization", f"Bearer {client.token}")
        req.add_header("Content-Type", content_type)
        try:
            with OPENER.open(req, timeout=5) as resp:
                return resp.status, resp.read()
        except urllib.error.HTTPError as err:
            with err:
                return err.code, err.read()

    for content_type in ("text/plain", "text/plain; charset=utf-8",
                         "application/x-www-form-urlencoded", "multipart/form-data; boundary=x"):
        status, reply = post(content_type)
        assert status == 415, (content_type, reply)
        assert json.loads(reply)["error"] == "unsupported_media_type"
    assert client.call("GET", "/api/v1/hubs")["hubs"] == []
    status, reply = post("Application/JSON; charset=utf-8")
    assert status == 200, reply
    assert [hub["hub_id"] for hub in client.call("GET", "/api/v1/hubs")["hubs"]] == ["hub-a"]


def test_summed_cost_never_overflows(client: Client, tmp_path: Path) -> None:
    huge_sig = sig("huge")
    problem_id = client.call(
        "POST", "/api/v1/reports", report("hub-a", huge_sig, title="huge cost")
    )["problem_id"]
    client.call("POST", "/api/v1/reports", report("hub-b", huge_sig))
    client.call("POST", "/api/v1/reports", unmeasured("hub-a", sig("blank"), title="no measure"))
    # Bypass validation (MAX_MEASURED_VALUE) so the test stays fast: two rows of 2**62
    # already sum past 2**63-1, where SQLite SUM() raises "integer overflow".
    conn = sqlite3.connect(tmp_path / "data" / exchange.DB_FILENAME)
    try:
        with conn:
            updated = conn.execute(
                "UPDATE reports SET lost_tokens = ? WHERE problem_id = ?", (2**62, problem_id)
            ).rowcount
    finally:
        conn.close()
    assert updated == 2

    listed = client.call("GET", "/api/v1/problems")["problems"]
    assert [problem["signature"] for problem in listed] == [huge_sig, sig("blank")]
    huge, blank = listed
    assert isinstance(huge["lost_tokens"], int) and huge["lost_tokens"] == 2**63
    assert huge["lost_seconds"] == 20
    assert blank["lost_seconds"] is None and blank["lost_tokens"] is None
    assert blank["measured_count"] == 0 and blank["unmeasured_count"] == 1

    page = client.page()
    huge_row = row_with(page, "huge cost")
    assert "<strong>20 s</strong>" in huge_row and f'title="{2**63:,} tokens"' in huge_row
    blank_row = row_with(page, "no measure")
    assert "Not measured" in blank_row and "0 s" not in blank_row


# --------------------------------------------------------------------------- browser login


def test_pages_redirect_to_login_without_a_session(client: Client) -> None:
    for path in ("/", "/?status=new", f"/?token={client.token}", "/index.html"):
        status, headers, body = client.request("GET", path, auth=None)
        assert status == 303, (path, body)
        assert headers["Location"] == "/login"
        assert "WWW-Authenticate" not in headers
    # The hub token is for hubs only and never opens a page.
    status, headers, _body = client.request("GET", "/")
    assert status == 303 and headers["Location"] == "/login"
    for cookie in ("aiwh_session=" + "A" * 43, "aiwh_session=short", "other=1", "aiwh_session"):
        status, headers, _body = client.request("GET", "/", auth=None, cookie=cookie)
        assert status == 303 and headers["Location"] == "/login", cookie


def test_login_sets_a_strict_session_cookie_and_opens_the_page(client: Client) -> None:
    status, headers, body = client.login()
    assert status == 303, body
    assert headers["Location"] == "/"
    parts = [part.strip() for part in headers["Set-Cookie"].split(";")]
    name, _, value = parts[0].partition("=")
    assert name == "aiwh_session" and re.fullmatch(r"[A-Za-z0-9_-]{43}", value)
    assert set(parts[1:]) == {"HttpOnly", "SameSite=Strict", "Path=/", "Max-Age=604800"}
    # Sessions are keyed by sha256 of the cookie value, never by the value itself.
    keys = set(client.server.sessions._sessions)
    assert keys == {hashlib.sha256(value.encode("ascii")).hexdigest()}
    cookie = f"aiwh_session={value}"
    status, headers, body = client.request("GET", "/", auth=None, cookie=cookie)
    assert status == 200
    page = body.decode("utf-8")
    assert "AIWorkHub Exchange" in page and f"Signed in as <strong>{OWNER}</strong>" in page
    assert '<form method="post" action="/logout">' in page
    for tile in ("Known hubs", "Open problems", "Measured lost time", "Lost tokens"):
        assert tile in page
    status, headers, _body = client.request("GET", "/login", auth=None, cookie=cookie)
    assert status == 303 and headers["Location"] == "/"
    # A login session never opens the machine API.
    status, headers, _body = client.request("GET", "/api/v1/problems", auth=None, cookie=cookie)
    assert status == 401


def test_wrong_password_and_unknown_user_get_one_generic_401(client: Client) -> None:
    replies = [
        client.login(password="wrong-password"),
        client.login(username="nobody", password=OWNER_PASSWORD),
        client.login(username="<script>x", password=""),
    ]
    for status, headers, body in replies:
        assert status == 401, body
        assert headers.get("Set-Cookie") is None
        assert headers["Content-Type"] == "text/html; charset=utf-8"
        page = body.decode("utf-8")
        assert '<p class="alert" role="alert">wrong username or password</p>' in page
        assert "<script" not in page.lower()
    assert "&lt;script&gt;x" in replies[2][2].decode("utf-8")
    assert len(client.server.sessions) == 0


def test_sixth_failed_login_within_the_window_answers_429(client: Client) -> None:
    for _ in range(5):
        assert client.login(password="wrong-password")[0] == 401
    status, headers, body = client.login()  # even the right password is refused now
    assert status == 429, body
    assert 14 * 60 < int(headers["Retry-After"]) <= 15 * 60
    assert headers.get("Set-Cookie") is None
    assert "Too many failed logins" in body.decode("utf-8")
    assert "default-src 'none'" in headers["Content-Security-Policy"]


def test_login_throttle_window_lockout_and_reset() -> None:
    now = [1000.0]
    throttle = exchange.LoginThrottle(clock=lambda: now[0])
    for _ in range(4):
        throttle.record_failure("10.0.0.1")
    now[0] += 15 * 60 + 1  # the four failures leave the window
    throttle.record_failure("10.0.0.1")
    assert throttle.retry_after("10.0.0.1") == 0
    for _ in range(4):
        throttle.record_failure("10.0.0.1")
    assert throttle.retry_after("10.0.0.1") == 15 * 60
    assert throttle.retry_after("10.0.0.2") == 0
    now[0] += 15 * 60 - 1
    assert throttle.retry_after("10.0.0.1") == 1
    now[0] += 1
    assert throttle.retry_after("10.0.0.1") == 0
    throttle.record_failure("10.0.0.2")
    throttle.reset("10.0.0.2")
    assert throttle.retry_after("10.0.0.2") == 0


def test_session_store_expires_and_stays_bounded() -> None:
    now = [0.0]
    store = exchange.SessionStore(max_age_seconds=10, capacity=2, clock=lambda: now[0])
    first = store.create("u1")
    assert store.lookup(first) == "u1"
    now[0] = 10.0
    assert store.lookup(first) is None
    second, _third, fourth = store.create("u2"), store.create("u3"), store.create("u4")
    assert len(store) == 2
    assert store.lookup(second) is None and store.lookup(fourth) == "u4"
    store.drop(fourth)
    assert store.lookup(fourth) is None


def test_logout_invalidates_the_session(client: Client) -> None:
    cookie = client.session_cookie()
    assert client.request("GET", "/", auth=None, cookie=cookie)[0] == 200
    status, headers, _body = client.form("/logout", {}, cookie=cookie)
    assert status == 303 and headers["Location"] == "/login"
    assert "Max-Age=0" in headers["Set-Cookie"]
    status, headers, _body = client.request("GET", "/", auth=None, cookie=cookie)
    assert status == 303 and headers["Location"] == "/login"


def test_login_page_without_accounts_shows_the_set_password_command(client: Client) -> None:
    users = client.server.store.data_dir / "users.json"
    users.unlink()
    status, headers, body = client.request("GET", "/login", auth=None)
    assert status == 200
    page = body.decode("utf-8")
    assert "No account exists yet" in page
    assert "set-password &lt;username&gt;" in page
    assert client.login()[0] == 401
    users.write_text("{not json", encoding="utf-8")
    page = client.request("GET", "/login", auth=None)[2].decode("utf-8")
    assert "cannot be read" in page and "No account exists yet" not in page
    assert client.login()[0] == 401


def test_html_responses_carry_security_headers_and_no_script(client: Client) -> None:
    cookie = client.session_cookie()
    responses = [
        client.request("GET", "/login", auth=None),
        client.request("GET", "/", auth=None, cookie=cookie),
        client.request("GET", "/", auth=None),
        client.login(password="wrong-password"),
    ]
    for status, headers, body in responses:
        assert headers["Content-Security-Policy"] == CSP, status
        assert headers["X-Content-Type-Options"] == "nosniff"
        assert headers["Content-Type"] == "text/html; charset=utf-8"
        assert "<script" not in body.decode("utf-8").lower()
    login_page = responses[0][2].decode("utf-8")
    assert 'method="post" action="/login"' in login_page
    assert 'name="username"' in login_page and 'type="password"' in login_page


def test_dashboard_tiles_status_pills_and_severity_chips(client: Client) -> None:
    kept = client.call("POST", "/api/v1/reports", report("hub-a", sig("kept"), title="kept one"))
    dropped = client.call(
        "POST", "/api/v1/reports",
        report("hub-b", sig("dropped"), title="dropped one", severity='"><i>odd'),
    )
    client.call("POST", f"/api/v1/problems/{dropped['problem_id']}/status", {"status": "rejected"})
    assert kept["merged"] is False

    odd = client.call(
        "POST", "/api/v1/reports",
        report("hub-b", sig("odd"), title="odd one", severity='"><i>odd'),
    )
    client.call("POST", f"/api/v1/problems/{odd['problem_id']}/status", {"status": "pulled"})

    page = client.page()
    assert "kept one" in page and "odd one" in page
    assert "dropped one" not in page, "a closed problem is not on the page"
    assert 'Open problems</div><div class="tile-value">2</div>' in page
    assert 'Known hubs</div><div class="tile-value">2</div>' in page
    # The cost is that of the listed problems: the declined one is not in it.
    assert 'Measured lost time</div><div class="tile-value">20 s</div>' in page
    assert 'Lost tokens</div><div class="tile-value">200</div>' in page
    assert 'href="/?status=open" aria-current="page"' in page
    for name in ("rejected", "fixed", "all"):
        assert f'href="/?status={name}"' not in page
    assert '<span class="chip sev-high">high</span>' in page
    assert '<span class="chip sev-other">&quot;&gt;&lt;i&gt;odd</span>' in page
    assert '<span class="small muted" title="100 tokens">100 tokens</span>' in page

    pulled = client.page("/?status=pulled")
    assert "odd one" in pulled and "kept one" not in pulled
    assert 'href="/?status=pulled" aria-current="page"' in pulled
    for old in ("all", "fixed", "rejected"):  # bookmarks of pages that are gone
        bookmarked = client.page(f"/?status={old}")
        assert "kept one" in bookmarked and "dropped one" not in bookmarked, old
        assert 'href="/?status=open" aria-current="page"' in bookmarked
    # The API still lists the closed ones: hubs ask it for their fixes.
    rejected = client.call("GET", "/api/v1/problems?status=rejected")["problems"]
    assert [problem["title"] for problem in rejected] == ["dropped one"]
    cookie = client.session_cookie()
    for path in ("/?status=bogus", "/?status=new&status=fixed"):
        assert client.request("GET", path, auth=None, cookie=cookie)[0] == 400


def test_closed_problems_do_not_pile_up(tmp_path: Path) -> None:
    store = exchange.ExchangeStore(tmp_path / "data")
    start = datetime(2026, 1, 1)

    def day(number: int) -> str:
        return (start + timedelta(days=number)).strftime("%Y-%m-%dT%H:%M:%SZ")

    def add(name: str, number: int) -> dict[str, Any]:
        return store.add_report(exchange.validate_report(report("hub-a", sig(name))), day(number))

    def rows(table: str) -> int:
        with store._connect() as conn:
            return int(conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0])

    ids = {name: add(name, 0)["problem_id"] for name in ("open", "fixed", "declined", "seen")}
    verdict = {"hub_id": "hub-a", "version": "9.0.0", "verdict": "confirmed_fixed"}
    store.confirm(ids["fixed"], verdict, day(0))
    store.set_status(ids["fixed"], {"status": "fixed", "fixed_in_version": "9.0.0"}, day(0))
    for name in ("declined", "seen"):
        store.set_status(ids[name], {"status": "rejected", "fixed_in_version": None}, day(0))
    assert rows("reports") == 4

    # A declined problem that is still reported stays declined and adds no evidence row.
    assert add("seen", 29) == {"problem_id": ids["seen"], "merged": True}
    assert rows("reports") == 4 and rows("problems") == 4

    add("open", 31)  # any report tidies: 'fixed' and 'declined' were quiet for 31 days
    left = {problem["id"]: problem["status"] for problem in store.list_problems(None)["problems"]}
    assert left == {ids["open"]: "new", ids["seen"]: "rejected"}
    assert rows("reports") == 3 and rows("confirmations") == 0

    # Reported again after that, it is a new problem under a new id.
    again = add("fixed", 32)
    assert again["merged"] is False and again["problem_id"] not in ids.values()


# --------------------------------------------------------------------------- page design

RENDER_NOW = "2026-01-01T12:00:00Z"
HOSTILE_ATTR = '" onmouseover="alert(1)" x="'
HOSTILE_ALL = HOSTILE + HOSTILE_ATTR


def _ago(seconds: int) -> str:
    moment = datetime.strptime(RENDER_NOW, "%Y-%m-%dT%H:%M:%SZ") - timedelta(seconds=seconds)
    return moment.strftime("%Y-%m-%dT%H:%M:%SZ")


def _problem(**over: Any) -> dict[str, Any]:
    problem: dict[str, Any] = {
        "id": 1,
        "signature": "ab" * 32,
        "title": "a problem",
        "tool": "tool-x",
        "kind": "stuck",
        "severity": "high",
        "status": "new",
        "fixed_in_version": None,
        "created_at": _ago(3600),
        "updated_at": _ago(60),
        "evidence_count": 2,
        "hub_count": 1,
        "measured_count": 2,
        "unmeasured_count": 0,
        "lost_seconds": 60.0,
        "lost_tokens": 100,
        "confirmations": dict.fromkeys(exchange.VERDICTS, 0),
        "confirmation_details": [],
        "confirmation_details_truncated": False,
    }
    problem.update(over)
    return problem


def _hub(**over: Any) -> dict[str, Any]:
    hub: dict[str, Any] = {
        "hub_id": "hub-1",
        "label": "desk",
        "version": "1.0.0",
        "last_seen": RENDER_NOW,
        "status": None,
        "status_at": None,
    }
    hub.update(over)
    return hub


def _summary(hubs: int = 0, **over: Any) -> dict[str, Any]:
    summary: dict[str, Any] = {
        "hubs": hubs,
        "problems_by_status": dict.fromkeys(exchange.PROBLEM_STATUSES, 0),
        "open_problems": 0,
        "measured_reports": 0,
        "lost_seconds": None,
        "lost_tokens": None,
    }
    summary.update(over)
    return summary


def _dashboard(
    problems: Any = (),
    hubs: Any = (),
    *,
    summary: dict[str, Any] | None = None,
    hubs_truncated: bool = False,
    problems_truncated: bool = False,
    status_filter: str = "open",
    offset: int = 0,
    user: str = "owner",
) -> str:
    listing = {
        "problems": list(problems),
        "limit": 100,
        "offset": offset,
        "next_offset": None,
        "truncated": problems_truncated,
    }
    return exchange.render_page(
        {"hubs": list(hubs), "truncated": hubs_truncated},
        listing,
        summary or _summary(len(hubs)),
        RENDER_NOW,
        user=user,
        status_filter=status_filter,
    )


def _detail(**over: Any) -> dict[str, Any]:
    detail: dict[str, Any] = {
        "problem": _problem(),
        "evidence_cases": [],
        "evidence_truncated": False,
        "version_history": [],
        "version_history_truncated": False,
        "opinion_note": "opinion is the reporting model's suggestion, not evidence",
        "related_problems": [],
        "related_truncated": False,
    }
    detail.update(over)
    return detail


def _problem_page(**over: Any) -> str:
    return exchange.render_problem_page(_detail(**over), RENDER_NOW, user="owner")


class _TagCollector(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.tags: set[tuple[str, tuple[str, ...]]] = set()
        self.urls: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self.tags.add((tag, tuple(sorted(name for name, _value in attrs))))
        self.urls.extend(v or "" for name, v in attrs if name in ("href", "src", "action"))


def _audit(page: str) -> tuple[set[tuple[str, tuple[str, ...]]], list[str]]:
    collector = _TagCollector()
    collector.feed(page)
    collector.close()
    return collector.tags, collector.urls


def test_status_words_come_from_one_fixed_table() -> None:
    assert exchange.STATUS_WORDS == {
        "new": "New",
        "pulled": "Received",
        "converted": "In work",
        "fixed": "Fixed",
        "rejected": "Declined",
    }
    assert set(exchange.STATUS_WORDS) == set(exchange.PROBLEM_STATUSES)
    assert set(exchange.STATUS_PILL_ORDER) < set(exchange.STATUS_FILTERS)
    assert set(exchange.VERDICT_WORDS) == set(exchange.VERDICTS)
    problems = [
        _problem(id=number, title=f"p-{status}", status=status)
        for number, status in enumerate(exchange.PROBLEM_STATUSES, 1)
    ]
    page = _dashboard(problems)
    for status, word in exchange.STATUS_WORDS.items():
        row = row_with(page, f"p-{status}")
        assert f'class="state state-{status}"' in row and f"{word}</span>" in row
    # URLs keep the stored word; the closed statuses have no filter.
    pills = page[page.index('aria-label="Filter problems by status"') :].split("</nav>")[0]
    assert re.findall(r'href="/\?status=(\w+)"[^>]*>([^<]+) <span>', pills) == [
        ("open", "Open"),
        ("new", "New"),
        ("pulled", "Received"),
        ("converted", "In work"),
    ]


@pytest.mark.parametrize(
    ("age", "state", "word"),
    [
        (-60, "on", "Online"),
        (0, "on", "Online"),
        (900, "on", "Online"),
        (901, "idle", "Idle"),
        (86400, "idle", "Idle"),
        (86401, "off", "Offline"),
    ],
)
def test_hub_online_idle_offline_boundaries(age: int, state: str, word: str) -> None:
    last_seen = _ago(age)
    assert exchange._hub_state(last_seen, RENDER_NOW) == state
    row = row_with(_dashboard(hubs=[_hub(last_seen=last_seen)]), "desk")
    assert f'class="hub hub-{state}"' in row and f"{word} &middot; seen" in row


def test_unreadable_last_seen_is_offline() -> None:
    assert exchange._hub_state("garbage", RENDER_NOW) == "off"
    assert exchange._hub_state(RENDER_NOW, "garbage") == "off"
    row = row_with(_dashboard(hubs=[_hub(last_seen="garbage")]), "desk")
    assert 'class="hub hub-off"' in row and "Offline &middot; seen garbage" in row


def test_known_hubs_tile_says_how_many_are_online_now() -> None:
    hubs = [
        _hub(hub_id="a", label="a-hub"),
        _hub(hub_id="b", label="b-hub", last_seen=_ago(600)),
        _hub(hub_id="c", label="c-hub", last_seen=_ago(7200)),
    ]
    page = _dashboard(hubs=hubs)
    assert '<div class="tile-value">3</div>' in page
    assert (
        '<div class="tile-note"><span class="dot dot-on" aria-hidden="true"></span>'
        "2 online now</div>"
    ) in page
    assert "at least 2 online now" in _dashboard(hubs=hubs, hubs_truncated=True)
    none = _dashboard(hubs=[_hub(last_seen=_ago(7200))])
    assert "0 online now" in none and 'class="dot dot-on"' not in none


def test_old_version_badge_marks_hubs_below_the_newest_comparable_version() -> None:
    hubs = [
        _hub(hub_id="n", label="newest", version="0.13.62"),
        _hub(hub_id="o", label="older", version="0.13.46"),
        _hub(hub_id="t", label="ninth", version="0.9.0"),
        _hub(hub_id="d", label="odd", version="dev-build"),
    ]
    page = _dashboard(hubs=hubs)
    assert page.count('class="ver ver-old"') == 2
    hint = "A newer version is in use on another hub"
    older = row_with(page, "older")
    assert f'<span class="ver ver-old" title="{hint}">0.13.46 &uarr;</span>' in older
    assert "0.9.0 &uarr;" in row_with(page, "ninth")
    assert '<span class="ver">0.13.62</span>' in row_with(page, "newest")
    assert '<span class="ver">dev-build</span>' in row_with(page, "odd")
    same = _dashboard(hubs=[_hub(hub_id="1"), _hub(hub_id="2", label="other")])
    assert 'class="ver ver-old"' not in same
    odd_only = _dashboard(hubs=[_hub(version="dev-build"), _hub(hub_id="2", version="x")])
    assert 'class="ver ver-old"' not in odd_only


def test_hub_card_has_the_id_in_a_title_and_the_counts_it_sent() -> None:
    hub = _hub(
        hub_id="hub-9f31",
        label="office",
        status={"workers_running": 3, "cards_pending": 4},
        status_at=_ago(120),
    )
    row = row_with(_dashboard(hubs=[hub]), "office")
    assert '<strong class="hub-name" title="hub-9f31">office</strong>' in row
    assert '<dl class="counts" title="Counts sent 2 min ago">' in row
    assert "<dt>Workers</dt><dd>3</dd>" in row and "<dt>Pending</dt><dd>4</dd>" in row
    assert "Roadmap" not in row and "Running" not in row


@pytest.mark.parametrize(
    ("value", "text"),
    [
        (0, "0"),
        (999, "999"),
        (1000, "1k"),
        (1200, "1.2k"),
        (9960, "10k"),
        (84000, "84k"),
        (310000, "310k"),
        (999999, "1M"),
        (1200000, "1.2M"),
        (2**63, "9223372T"),
    ],
)
def test_short_token_form(value: int, text: str) -> None:
    assert exchange._short_number(value) == text


def test_dashboard_row_shows_time_tokens_bar_reports_and_fixed_version() -> None:
    big = _problem(
        id=1, title="cost-big", lost_seconds=7200.0, lost_tokens=1_234_567, evidence_count=9,
        hub_count=3, status="fixed", fixed_in_version="1.2.3",
    )
    small = _problem(
        id=2, title="cost-small", lost_seconds=1800.0, lost_tokens=84_000, unmeasured_count=1,
        evidence_count=1, hub_count=1, status="converted", severity="critical",
    )
    none = _problem(
        id=3, title="cost-none", lost_seconds=None, lost_tokens=None, measured_count=0,
        unmeasured_count=1, severity='"><x>',
    )
    page = _dashboard([big, small, none])
    big_row = row_with(page, "cost-big")
    assert "<strong>2 h 0 min</strong>" in big_row and 'style="width:100%"' in big_row
    assert '<span class="small muted" title="1,234,567 tokens">1.2M tokens</span>' in big_row
    assert "9 reports from 3 hubs" in big_row and "in 1.2.3" in big_row
    assert 'class="problem edge-high"' in big_row and "state-fixed" in big_row
    small_row = row_with(page, "cost-small")
    assert "<strong>30 min 0 s</strong>" in small_row and 'style="width:25%"' in small_row
    assert "84k tokens" in small_row and "+1 not measured" in small_row
    assert "1 report from 1 hub" in small_row and "in 1.2.3" not in small_row
    assert 'class="problem edge-critical"' in small_row
    none_row = row_with(page, "cost-none")
    assert "<strong>Not measured</strong>" in none_row and "no numbers sent" in none_row
    assert 'class="meter meter-none"' in none_row and 'style="width' not in none_row
    # An unknown severity has a chip but no edge colour class.
    assert 'class="problem"' in none_row
    assert "Confirmations" not in page


def test_cost_bar_handles_a_zero_or_missing_maximum() -> None:
    assert exchange._percent(None, 10) is None
    assert exchange._percent(5, None) == 0 and exchange._percent(5, 0) == 0
    assert exchange._percent(0, 0) == 0
    assert exchange._percent(5, 10) == 50 and exchange._percent(20, 10) == 100
    assert exchange._percent(float("inf"), float("inf")) == 0
    free = _dashboard([_problem(id=1, title="free", lost_seconds=0.0, lost_tokens=0)])
    assert 'style="width:0%"' in free
    missing = _dashboard(
        [_problem(id=1, title="none", lost_seconds=None, lost_tokens=None, measured_count=0)]
    )
    assert 'style="width' not in missing and 'class="meter meter-none"' in missing


def test_summary_tiles_use_short_tokens_with_the_exact_number_in_a_title() -> None:
    by_status = dict.fromkeys(exchange.PROBLEM_STATUSES, 0)
    by_status.update(new=2, pulled=1, rejected=1, fixed=1)
    summary = _summary(
        2, problems_by_status=by_status, open_problems=3, measured_reports=3,
        lost_seconds=3700.0, lost_tokens=1_234_567,
    )
    page = _dashboard(summary=summary)
    assert (
        '<div class="tile" title="1,234,567 tokens"><div class="tile-label">Lost tokens</div>'
        '<div class="tile-value">1.2M</div>'
    ) in page
    assert '<div class="tile-value">1 h 1 min</div>' in page
    assert "2 new, 1 received" in page and "summed over 3 measured reports" in page


def test_empty_dashboard_shows_the_empty_state() -> None:
    page = _dashboard()
    assert '<div class="empty">' in page and "No open problems." in page
    assert '<ol class="problems">' not in page and "No hubs yet." in page
    assert "nothing waits" in page and "none measured" in page
    filtered = _dashboard(status_filter="converted")
    assert "No problems with status In work." in filtered


def test_dashboard_keeps_its_truncation_notes_and_pager() -> None:
    page = _dashboard(
        [_problem()], hubs=[_hub()], hubs_truncated=True, problems_truncated=True
    )
    assert "more on the next page" in page and "list truncated" in page
    assert 'rel="next"' in page and 'rel="prev"' not in page
    later = _dashboard([_problem()], offset=100)
    assert 'rel="prev"' in later and 'rel="next"' not in later


def test_problem_page_stepper_and_declined_problem() -> None:
    page = _problem_page(problem=_problem(status="converted"))
    assert page.count('<li class="done"><b></b>') == 2
    assert (
        '<li class="now" aria-current="step"><b></b>In work</li><li><b></b>Fixed</li>'
    ) in page
    declined = _problem_page(problem=_problem(status="rejected"))
    assert '<span class="state state-rejected">Declined</span>' in declined
    assert 'class="stepper"' not in declined


def test_problem_page_tiles_and_unmeasured_problem() -> None:
    page = _problem_page(
        problem=_problem(
            lost_seconds=3720.0, lost_tokens=310_000, evidence_count=4, measured_count=3,
            unmeasured_count=1, hub_count=2,
        )
    )
    assert '<div class="tile-value">1 h 2 min</div>' in page
    assert '<div class="tile" title="310,000 tokens"><div class="tile-label">Lost tokens</div>' in page
    assert "3 measured, 1 without numbers" in page
    assert '<div class="tile-label">Hubs affected</div><div class="tile-value">2</div>' in page
    blank = _problem_page(
        problem=_problem(lost_seconds=None, lost_tokens=None, measured_count=0, unmeasured_count=2)
    )
    assert blank.count("<strong>Not measured") == 0 and "no report sent numbers" in blank
    assert '<div class="tile-value">Not measured</div>' in blank


def test_problem_page_cost_by_version_bars() -> None:
    def item(version: str, seconds: float | None, occurrences: int | None, sample: str) -> dict:
        measured = seconds is not None
        return {
            "version": version,
            "reports": 1,
            "measured_reports": int(measured),
            "unmeasured_reports": int(not measured),
            "occurrences": occurrences,
            "lost_seconds": seconds,
            "lost_tokens": 5000 if measured else None,
            "sample": sample,
        }

    history = [
        item("0.13.58", 2290.0, 14, "sufficient"),
        item("0.13.62", 229.0, 2, "insufficient"),
        item("0.13.70", None, None, "insufficient"),
    ]
    page = _problem_page(version_history=history, version_history_truncated=True)
    rows = re.findall(r'<tr><th scope="row">.*?</tr>', page, re.S)
    assert len(rows) == 3
    assert 'style="width:100%"' in rows[0] and "38 min 10 s" in rows[0] and "14 times" in rows[0]
    assert 'title="5,000 tokens"' in rows[0] and "small sample" not in rows[0]
    assert 'style="width:10%"' in rows[1] and "3 min 49 s" in rows[1] and "2 times" in rows[1]
    assert "small sample" in rows[1]
    assert "Not measured" in rows[2] and 'class="meter meter-none"' in rows[2]
    assert "oldest versions omitted" in page
    zero = _problem_page(version_history=[item("1.0.0", 0.0, 1, "insufficient")])
    assert 'style="width:0%"' in zero and "oldest versions omitted" not in zero


def test_problem_page_confirmations_evidence_ages_and_suggestions() -> None:
    def verdict(hub: str, name: str) -> dict[str, str]:
        return {"hub_id": hub, "version": "0.13.62", "verdict": name, "created_at": _ago(5)}

    problem = _problem(
        confirmation_details=[
            verdict("hub-b", "confirmed_fixed"),
            verdict("hub-a", "still_present"),
            verdict("hub-c", "not_observed"),
        ],
        confirmation_details_truncated=True,
    )
    measured_case = {
        "hub_id": "hub-a",
        "version": "0.13.62",
        "conditions": {"os": "windows", "files": "40000"},
        "occurrences": 2,
        "cost": {"lost_seconds": 166.0, "lost_tokens": 12000},
        "opinion": "slice it",
        "created_at": _ago(3 * 3600),
    }
    blank_case = {
        "hub_id": "hub-b",
        "version": "0.13.60",
        "conditions": {},
        "occurrences": None,
        "cost": None,
        "opinion": "",
        "created_at": _ago(4 * 86400),
    }
    related = [{"id": 9, "signature": "ef" * 32, "title": "kin", "status": "fixed"}]
    page = _problem_page(
        problem=problem,
        evidence_cases=[measured_case, blank_case],
        evidence_truncated=True,
        related_problems=related,
        related_truncated=True,
    )
    for text in (
        '<li class="ok"><b>Works</b> hub-b <span class="ver">0.13.62</span></li>',
        '<li class="bad"><b>Still happens</b> hub-a <span class="ver">0.13.62</span></li>',
        '<li class="na"><b>Not seen</b> hub-c <span class="ver">0.13.62</span></li>',
        '<li class="na"><b>&hellip;</b>',
        '<span class="kv"><b>os</b>windows</span>',
        '<span class="kv"><b>files</b>40000</span>',
        f'<td class="nowrap" title="{measured_case["created_at"]}">3 h ago</td>',
        f'<td class="nowrap" title="{blank_case["created_at"]}">4 d ago</td>',
        '<td class="num" title="12,000 tokens">2 min 46 s</td>',
        '<td class="num">2 times</td>',
        '<td class="num"><span class="muted">Not measured</span></td>',
        "<blockquote>slice it</blockquote>",
        '<figcaption>hub-a <span class="ver">0.13.62</span></figcaption>',
        '<a href="/problems/9">kin</a> <span class="state state-fixed">',
        "2 reports, list truncated",
    ):
        assert text in page, text
    assert page.count("<blockquote>") == 1
    assert "Signature <code title=" + chr(34) + "ab" * 32 in page
    assert ">abababababab</code>" in page


def test_problem_page_empty_states() -> None:
    page = _problem_page()
    for text in (
        "No evidence cases.",
        "No reports.",
        "No suggestion was reported.",
        "No known related problems.",
        "No hub has confirmed or denied the fix yet.",
    ):
        assert text in page, text


def test_versions_page_is_a_list_of_hub_cards_with_old_version_badges() -> None:
    view = {
        "hubs": [
            {"hub_id": "n", "label": "newest-hub", "version": "1.10.0", "comparable": True,
             "problems": []},
            {"hub_id": "o", "label": "older-hub", "version": "1.9.0", "comparable": True,
             "problems": [{"id": 4, "title": "fix-me", "fixed_in_version": "1.10.0"}]},
            {"hub_id": "d", "label": "odd-hub", "version": "dev-build", "comparable": False,
             "problems": []},
        ],
        "truncated": True,
    }
    page = exchange.render_versions_page(view, RENDER_NOW, user="owner")
    assert '<ul class="hubs hubs-wide">' in page
    cards = page.split('<li class="hub hub-wide">')[1:]
    assert len(cards) == 3
    assert "newest in use: 1.10.0" in page and "3 hubs" in page and "list truncated" in page
    assert "No reported problem is waiting for an update here." in cards[0]
    assert '<span class="ver">1.10.0</span>' in cards[0]
    assert '<span class="ver ver-old" title="A newer version' in cards[1]
    assert '<a href="/problems/4">fix-me</a> <span class="ver">1.10.0</span>' in cards[1]
    assert "cannot compare" in cards[2] and 'class="ver ver-old"' not in cards[2]
    assert '<strong class="hub-name" title="o">older-hub</strong>' in cards[1]
    # The view has no last-seen time, so no card claims a state, in words or as a dot.
    assert not any(word in page for word in ("Online", "Idle", "Offline", 'class="dot'))
    assert '<a href="/versions" aria-current="page">Versions</a>' in page
    empty = exchange.render_versions_page({"hubs": [], "truncated": False}, RENDER_NOW, user="o")
    assert "No hubs yet." in empty and "newest in use" not in empty


def test_only_the_dashboard_refreshes_and_the_current_tab_is_marked(client: Client) -> None:
    problem_id = client.call("POST", "/api/v1/reports", report("hub-a", sig("tab")))["problem_id"]
    refresh = '<meta http-equiv="refresh" content="30">'
    dashboard = client.page()
    assert refresh in dashboard
    for path in ("/versions", f"/problems/{problem_id}"):
        assert refresh not in client.page(path), path
    login = client.request("GET", "/login", auth=None)[2].decode("utf-8")
    assert refresh not in login
    tabs = '<a href="/" aria-current="page">Problems</a><a href="/versions">Versions</a>'
    assert tabs in dashboard
    versions = client.page("/versions")
    assert '<a href="/">Problems</a><a href="/versions" aria-current="page">Versions</a>' in versions
    assert tabs in client.page(f"/problems/{problem_id}")
    # The tab and the "Open" pill.
    assert dashboard.count('aria-current="page"') == 2


def test_every_stored_value_is_escaped_on_every_page() -> None:
    def pages(text: str) -> dict[str, str]:
        created = _ago(7200)
        problem = _problem(
            id=7, title=text, tool=text, kind=text, severity=text, status="fixed",
            fixed_in_version=text, signature="cd" * 32,
            confirmation_details=[
                {"hub_id": text, "version": text, "verdict": "confirmed_fixed", "created_at": created},
                {"hub_id": text, "version": text, "verdict": text, "created_at": created},
            ],
        )
        hubs = [
            _hub(hub_id=text, label=text, version=text, status={"cards_pending": 3},
                 status_at=created),
            _hub(hub_id="old", label="old", version="0.1.0"),
            _hub(hub_id="new", label="new", version="9.9.9", last_seen=text),
        ]
        case = {
            "hub_id": text, "version": text, "conditions": {text: text}, "occurrences": 2,
            "cost": {"lost_seconds": 5.0, "lost_tokens": 9}, "opinion": text, "created_at": text,
        }
        history = [
            {"version": text, "reports": 1, "measured_reports": 1, "unmeasured_reports": 0,
             "occurrences": 2, "lost_seconds": 5.0, "lost_tokens": 9, "sample": "insufficient"}
        ]
        detail = _detail(
            problem=problem,
            evidence_cases=[case],
            version_history=history,
            related_problems=[{"id": 9, "signature": "ef" * 32, "title": text, "status": text}],
        )
        view = {
            "hubs": [
                {"hub_id": text, "label": text, "version": text, "comparable": False,
                 "problems": []},
                {"hub_id": "h2", "label": text, "version": "1.0.0", "comparable": True,
                 "problems": [{"id": 3, "title": text, "fixed_in_version": text}]},
            ],
            "truncated": False,
        }
        return {
            "dashboard": _dashboard([problem], hubs, user=text),
            "problem": exchange.render_problem_page(detail, RENDER_NOW, user=text),
            "versions": exchange.render_versions_page(view, RENDER_NOW, user=text),
            "login": exchange.render_login_page(accounts="missing", error=text, username=text),
        }

    benign, hostile = pages("plain"), pages(HOSTILE_ALL)
    assert set(benign) == set(hostile) == {"dashboard", "problem", "versions", "login"}
    for name, page in hostile.items():
        lowered = page.lower()
        assert "<script" not in lowered, name
        assert "http://" not in lowered and "https://" not in lowered, name
        assert HOSTILE_ESCAPED in page, name
        tags, urls = _audit(page)
        # The hostile text adds no tag and no attribute: it never left its quotes.
        assert tags == _audit(benign[name])[0], name
        assert not [a for _tag, attrs in tags for a in attrs if a.startswith("on")], name
        assert all(url.startswith("/") for url in urls), name
    assert exchange.HTML_SECURITY_HEADERS["Content-Security-Policy"] == CSP


def test_stylesheet_is_light_dark_and_narrow_and_has_no_outside_reference() -> None:
    css = exchange.PAGE_CSS
    assert css.count("{") == css.count("}") and "<" not in css
    assert "prefers-color-scheme:dark" in css and "max-width:720px" in css
    for rule in (".top{position:sticky", ".stepper", ".meter-none", ".ver-old", ".login .notice pre{"):
        assert rule in css, rule
    assert "url(" not in css and "@import" not in css and "http" not in css


def test_a_second_server_cannot_bind_a_port_in_use(tmp_path: Path) -> None:
    assert exchange.ExchangeServer.allow_reuse_address is (os.name != "nt")
    with _serve(tmp_path / "first") as served, pytest.raises(OSError):
        exchange.build_server("127.0.0.1", served.port, tmp_path / "second", served.token)


# --------------------------------------------------------------------------- set-password


def test_set_password_from_stdin_stores_only_a_pbkdf2_record(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    data = tmp_path / "data"
    monkeypatch.setattr(sys, "stdin", io.StringIO("s3cret-pass\n"))
    assert exchange.main(["set-password", "alice", "--data", str(data)]) == 0
    text = (data / "users.json").read_text(encoding="utf-8")
    assert "s3cret-pass" not in text
    record = json.loads(text)["alice"]
    assert set(record) == {"salt", "iterations", "hash"}
    assert record["iterations"] >= 600_000
    expected = hashlib.pbkdf2_hmac(
        "sha256", b"s3cret-pass", bytes.fromhex(record["salt"]), record["iterations"]
    )
    assert record["hash"] == expected.hex()

    monkeypatch.setattr(sys, "stdin", io.StringIO("another-pass\r\n"))
    assert exchange.main(["set-password", "bob", "--data", str(data)]) == 0
    users = json.loads((data / "users.json").read_text(encoding="utf-8"))
    assert users["alice"] == record and set(users) == {"alice", "bob"}
    assert sorted(path.name for path in data.iterdir()) == ["users.json"]
    assert exchange.verify_login(users, "bob", "another-pass")
    assert not exchange.verify_login(users, "bob", "s3cret-pass")


def test_set_password_refuses_short_passwords_and_bad_input(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    data = tmp_path / "data"
    for username, line in (
        ("alice", "short7c\n"),
        ("alice", ""),
        ("alice", "x" * 1025 + "\n"),
        ("bad name", "long-enough-pass\n"),
    ):
        monkeypatch.setattr(sys, "stdin", io.StringIO(line))
        assert exchange.main(["set-password", username, "--data", str(data)]) == 2, line
    err = capsys.readouterr().err
    assert "8..1024 characters; got 7" in err and "username must be" in err
    assert not (data / "users.json").exists()
    data.mkdir()
    (data / "users.json").write_text("{not json", encoding="utf-8")
    monkeypatch.setattr(sys, "stdin", io.StringIO("long-enough-pass\n"))
    assert exchange.main(["set-password", "alice", "--data", str(data)]) == 1
    assert (data / "users.json").read_text(encoding="utf-8") == "{not json"


class _Tty(io.StringIO):
    def isatty(self) -> bool:
        return True


def test_set_password_on_a_tty_asks_twice(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    data = tmp_path / "data"
    answers = iter(["first-password", "other-password", "same-password", "same-password"])
    monkeypatch.setattr(sys, "stdin", _Tty(""))
    monkeypatch.setattr(exchange.getpass, "getpass", lambda prompt="": next(answers))
    assert exchange.main(["set-password", "alice", "--data", str(data)]) == 2
    assert not (data / "users.json").exists()
    assert exchange.main(["set-password", "alice", "--data", str(data)]) == 0
    assert "alice" in json.loads((data / "users.json").read_text(encoding="utf-8"))


# --------------------------------------------------------------------------- connection cap

NOW = "2026-01-01T00:00:00Z"


@pytest.mark.wall_clock_bound
def test_connection_cap_answers_503_quickly_and_slots_come_back(tmp_path: Path) -> None:
    from conftest import wall_clock_scale

    scale = wall_clock_scale()
    with _serve(tmp_path, max_connections=2) as client:
        assert client.server.max_connections == 2
        holders = [
            socket.create_connection((client.host, client.port), timeout=5) for _ in range(2)
        ]
        try:
            started = time.monotonic()
            status, headers, body = client.request("GET", "/api/v1/hubs")
            assert time.monotonic() - started < 3.0 * scale
            assert status == 503
            assert headers["Retry-After"] == "1" and headers["Connection"] == "close"
            reply = json.loads(body)
            assert reply["error"] == "server_busy" and reply["status"] == 503
            assert "limit of 2" in reply["reason"]
        finally:
            for holder in holders:
                holder.close()
        deadline = time.monotonic() + 5.0 * scale
        status = 0
        while status != 200 and time.monotonic() < deadline:
            status = client.request("GET", "/api/v1/hubs")[0]
            time.sleep(0.02)
        assert status == 200, "the slots of the closed connections were not given back"
        # More sequential requests than slots: every finished request freed its slot.
        assert [client.request("GET", "/api/v1/hubs")[0] for _ in range(6)] == [200] * 6


def test_default_connection_cap_derives_from_cpu_count_and_flag_overrides(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(exchange.os, "cpu_count", lambda: 16)
    assert exchange.default_max_connections() == 16 * exchange.CONNECTIONS_PER_CPU
    monkeypatch.setattr(exchange.os, "cpu_count", lambda: None)
    assert exchange.default_max_connections() == exchange.MIN_MAX_CONNECTIONS
    assert exchange.parse_args(["--token-file", "t"]).max_connections is None
    assert exchange.parse_args(["--token-file", "t", "--max-connections", "7"]).max_connections == 7
    for bad in ("0", "-1", "many", str(exchange.MAX_CONNECTIONS_LIMIT + 1)):
        with pytest.raises(SystemExit):
            exchange.parse_args(["--token-file", "t", "--max-connections", bad])
    token = "test-" + secrets.token_hex(16)
    with pytest.raises(ValueError, match="max_connections"):
        exchange.build_server("127.0.0.1", 0, tmp_path / "data", token, max_connections=0)
    with _serve(tmp_path / "default") as client:
        assert client.server.max_connections == exchange.default_max_connections()


# --------------------------------------------------------------------------- migrations


def _user_version(db_path: Path) -> int:
    conn = sqlite3.connect(db_path)
    try:
        return int(conn.execute("PRAGMA user_version").fetchone()[0])
    finally:
        conn.close()


def _set_user_version(db_path: Path, version: int) -> None:
    conn = sqlite3.connect(db_path)
    try:
        conn.execute(f"PRAGMA user_version = {version}")
        conn.commit()
    finally:
        conn.close()


def test_fresh_database_is_stamped_with_the_latest_schema_version(tmp_path: Path) -> None:
    versions = [version for version, _statements in exchange.MIGRATIONS]
    assert versions == list(range(1, len(versions) + 1))
    store = exchange.ExchangeStore(tmp_path / "data")
    assert store.schema_version == versions[-1]
    assert _user_version(store.db_path) == versions[-1]
    again = exchange.ExchangeStore(tmp_path / "data")
    assert again.schema_version == versions[-1] and _user_version(again.db_path) == versions[-1]


def test_unversioned_database_opens_as_version_one_without_data_loss(tmp_path: Path) -> None:
    data = tmp_path / "data"
    store = exchange.ExchangeStore(data)
    added = store.add_report(exchange.validate_report(report("hub-a", sig("old"))), NOW)
    store.confirm(
        added["problem_id"],
        {"hub_id": "hub-b", "version": "1.0.0", "verdict": "confirmed_fixed"},
        NOW,
    )
    # What a database from before versioning looks like: the same tables, user_version 0.
    _set_user_version(store.db_path, 0)
    assert _user_version(store.db_path) == 0

    reopened = exchange.ExchangeStore(data)
    assert reopened.schema_version == len(exchange.MIGRATIONS)
    assert _user_version(reopened.db_path) == len(exchange.MIGRATIONS)
    listing = reopened.list_problems(None)
    assert [problem["id"] for problem in listing["problems"]] == [added["problem_id"]]
    assert listing["problems"][0]["evidence_count"] == 1
    assert listing["problems"][0]["confirmations"]["confirmed_fixed"] == 1
    assert {hub["hub_id"] for hub in reopened.list_hubs()["hubs"]} == {"hub-a", "hub-b"}


def test_migration_steps_run_in_order_once_and_roll_back_as_a_whole(tmp_path: Path) -> None:
    store = exchange.ExchangeStore(tmp_path / "data")
    released = len(exchange.MIGRATIONS)
    step_a = (released + 1, ("CREATE TABLE IF NOT EXISTS extra_two (x INTEGER)",))
    step_b = (
        released + 2,
        ("CREATE TABLE IF NOT EXISTS extra_three (x INTEGER)", "INSERT INTO extra_two VALUES (1)"),
    )
    steps = (*exchange.MIGRATIONS, step_a, step_b)
    last = released + 2

    def tables(conn: sqlite3.Connection) -> set[str]:
        return {
            row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
        }

    with store._connect() as conn:
        assert store._migrate(conn, steps) == last
        assert store._migrate(conn, steps) == last, "a second run finds nothing left to do"
        assert conn.execute("SELECT COUNT(*) FROM extra_two").fetchone()[0] == 1
        broken = (
            *steps,
            (last + 1, ("CREATE TABLE extra_four (x INTEGER)", "THIS IS NOT SQL")),
        )
        with pytest.raises(sqlite3.Error):
            store._migrate(conn, broken)
        assert conn.execute("PRAGMA user_version").fetchone()[0] == last
        assert "extra_four" not in tables(conn), "a failed step rolls the whole run back"
        assert not conn.in_transaction
        gap = (*exchange.MIGRATIONS, (released + 2, ("SELECT 1",)))
        with pytest.raises(RuntimeError, match="in order"):
            store._migrate(conn, gap)
        assert not conn.in_transaction


def test_database_from_a_newer_server_is_refused_untouched(tmp_path: Path) -> None:
    data = tmp_path / "data"
    store = exchange.ExchangeStore(data)
    store.hello({"hub_id": "hub-a", "label": "A", "version": "1.0.0"}, NOW)
    _set_user_version(store.db_path, 99)
    with pytest.raises(RuntimeError, match="schema version 99"):
        exchange.ExchangeStore(data)
    assert _user_version(store.db_path) == 99
    assert [hub["hub_id"] for hub in store.list_hubs()["hubs"]] == ["hub-a"]


# --------------------------------------------------------------------------- pagination


def _seed_problems(client: Client, count: int) -> list[int]:
    return [
        client.call(
            "POST", "/api/v1/reports", report("hub-a", sig(f"page-{i}"), title=f"paged {i}")
        )["problem_id"]
        for i in range(count)
    ]


def test_problem_list_pages_with_limit_and_offset(client: Client) -> None:
    ids = _seed_problems(client, 5)
    full = client.call("GET", "/api/v1/problems")
    assert (full["limit"], full["offset"]) == (100, 0)
    assert full["truncated"] is False and full["next_offset"] is None
    assert [problem["id"] for problem in full["problems"]] == ids

    first = client.call("GET", "/api/v1/problems?limit=2")
    assert [problem["id"] for problem in first["problems"]] == ids[:2]
    assert first["truncated"] is True and first["next_offset"] == 2 and first["limit"] == 2
    last = client.call("GET", "/api/v1/problems?limit=2&offset=4")
    assert [problem["id"] for problem in last["problems"]] == ids[4:]
    assert last["truncated"] is False and last["next_offset"] is None and last["offset"] == 4
    beyond = client.call("GET", "/api/v1/problems?limit=2&offset=5")
    assert beyond["problems"] == [] and beyond["truncated"] is False
    filtered = client.call("GET", "/api/v1/problems?status=new&limit=1&offset=1")
    assert [problem["id"] for problem in filtered["problems"]] == ids[1:2]

    walked: list[int] = []
    offset: int | None = 0
    while offset is not None:
        page = client.call("GET", f"/api/v1/problems?limit=2&offset={offset}")
        walked += [problem["id"] for problem in page["problems"]]
        offset = page["next_offset"]
    assert walked == ids


@pytest.mark.parametrize(
    "query",
    [
        "limit=0",
        "limit=501",
        "limit=-1",
        "limit=abc",
        "limit=",
        "limit=1.5",
        "limit=99999999999",
        "offset=-1",
        "offset=1000000001",
        "offset=x",
        "limit=2&limit=3",
        "offset=1&offset=2",
    ],
)
def test_problem_list_refuses_out_of_range_paging(client: Client, query: str) -> None:
    status, _headers, body = client.request("GET", "/api/v1/problems?" + query)
    assert status == 400, body
    assert json.loads(body)["error"] == "invalid_request"


def test_problem_list_accepts_the_paging_bounds(client: Client) -> None:
    _seed_problems(client, 1)
    top = client.call("GET", "/api/v1/problems?limit=500&offset=0")
    assert top["limit"] == 500 and len(top["problems"]) == 1
    assert client.call("GET", "/api/v1/problems?limit=1")["limit"] == 1
    far = client.call("GET", f"/api/v1/problems?offset={exchange.MAX_PAGE_OFFSET}")
    assert far["problems"] == [] and far["truncated"] is False
    store = client.server.store
    for kwargs in ({"limit": 0}, {"limit": 501}, {"offset": -1}):
        with pytest.raises(ValueError):
            store.list_problems(None, **kwargs)


def test_confirmations_load_only_for_the_returned_page(
    client: Client, monkeypatch: pytest.MonkeyPatch
) -> None:
    ids = _seed_problems(client, 5)
    for problem_id in (ids[0], ids[4]):
        client.call(
            "POST",
            f"/api/v1/problems/{problem_id}/confirmations",
            {"hub_id": "hub-b", "version": "1.0.0", "verdict": "confirmed_fixed"},
        )
    statements: list[str] = []
    original = exchange.ExchangeStore._connect

    @contextlib.contextmanager
    def traced(self: Any) -> Iterator[sqlite3.Connection]:
        with original(self) as conn:
            conn.set_trace_callback(statements.append)
            yield conn

    monkeypatch.setattr(exchange.ExchangeStore, "_connect", traced)

    def confirmation_queries() -> list[str]:
        return [text for text in statements if "FROM confirmations" in text]

    page = client.call("GET", "/api/v1/problems?limit=2")
    assert [problem["id"] for problem in page["problems"]] == ids[:2]
    assert [problem["confirmations"]["confirmed_fixed"] for problem in page["problems"]] == [1, 0]
    queries = confirmation_queries()
    assert len(queries) == 1
    marks = re.search(r"IN \(([0-9?, ]+)\)", queries[0])
    assert marks is not None and len(marks.group(1).split(",")) == 2
    statements.clear()
    empty = client.call("GET", "/api/v1/problems?limit=2&offset=50")
    assert empty["problems"] == [] and confirmation_queries() == []


def test_dashboard_pages_with_limit_and_offset(client: Client) -> None:
    _seed_problems(client, 3)
    first = client.page("/?limit=1")
    assert "paged 0" in first and "paged 1" not in first
    assert 'rel="next"' in first and 'rel="prev"' not in first
    assert 'href="/?status=open&amp;limit=1&amp;offset=1"' in first
    middle = client.page("/?limit=1&offset=1")
    assert "paged 1" in middle and "paged 0" not in middle and "paged 2" not in middle
    assert 'href="/?status=open&amp;limit=1&amp;offset=0"' in middle
    assert 'href="/?status=open&amp;limit=1&amp;offset=2"' in middle
    last = client.page("/?status=new&limit=1&offset=2")
    assert "paged 2" in last and 'rel="next"' not in last and 'rel="prev"' in last
    whole = client.page("/")
    assert all(f"paged {i}" in whole for i in range(3))
    assert 'rel="next"' not in whole and 'rel="prev"' not in whole
    cookie = client.session_cookie()
    for path in ("/?limit=0", "/?limit=501", "/?offset=-1", "/?limit=1&limit=2"):
        assert client.request("GET", path, auth=None, cookie=cookie)[0] == 400, path


# --------------------------------------------------------------------------- hub status


def _hello(label: str, **extra: Any) -> dict[str, Any]:
    return {"hub_id": "hub-" + label, "label": label, "version": "1.0.0", **extra}


def test_hello_status_is_stored_listed_shown_and_replaced(client: Client) -> None:
    sent = {"cards_pending": 4, "cards_review": 0, "needfix_open": 7}
    client.call("POST", "/api/v1/hello", _hello("statushub", status=sent))
    [hub] = client.call("GET", "/api/v1/hubs")["hubs"]
    assert hub["status"] == sent and re.fullmatch(r"\d{4}-\d\d-\d\dT[\d:]{8}Z", hub["status_at"])
    row = row_with(client.page(), "statushub")
    for cell in ("<dt>Pending</dt><dd>4</dd>", "<dt>Review</dt><dd>0</dd>", "<dt>NeedFix</dt><dd>7</dd>"):
        assert cell in row
    assert "Running" not in row and "Workers" not in row and "Roadmap" not in row
    assert re.search(r"Online &middot; seen \d+ s ago", row)
    assert re.search(r'title="Counts sent \d+ s ago"', row) and "No status sent yet" not in row
    client.call("POST", "/api/v1/hello", _hello("statushub", status={"cards_pending": 1}))
    [hub] = client.call("GET", "/api/v1/hubs")["hubs"]
    assert hub["status"] == {"cards_pending": 1}, "a second hello replaces the counts"


def test_hello_without_status_shows_no_status_or_keeps_the_earlier_one(client: Client) -> None:
    client.call("POST", "/api/v1/hello", _hello("plainhub"))
    client.call("POST", "/api/v1/hello", _hello("keptstatus", status={"workers_running": 2}))
    first = {h["hub_id"]: h for h in client.call("GET", "/api/v1/hubs")["hubs"]}
    assert first["hub-plainhub"]["status"] is None and first["hub-plainhub"]["status_at"] is None
    assert "No status sent yet" in row_with(client.page(), "plainhub")
    client.call("POST", "/api/v1/hello", _hello("keptstatus"))
    after = {h["hub_id"]: h for h in client.call("GET", "/api/v1/hubs")["hubs"]}
    assert after["hub-keptstatus"]["status"] == {"workers_running": 2}
    assert after["hub-keptstatus"]["status_at"] == first["hub-keptstatus"]["status_at"]
    assert "<dt>Workers</dt><dd>2</dd>" in row_with(client.page(), "keptstatus")


@pytest.mark.parametrize(
    "status",
    [
        {"secret_title": 1},
        {"cards_pending": "3"},
        {"cards_pending": 1.5},
        {"cards_pending": 2.0},
        {"cards_pending": True},
        {"cards_pending": -1},
        {"cards_pending": None},
        ["cards_pending"],
        "cards_pending",
        7,
    ],
)
def test_hello_refuses_a_bad_status_and_stores_nothing(client: Client, status: Any) -> None:
    reply = client.request("POST", "/api/v1/hello", _hello("badhub", status=status))
    assert reply[0] == 400, reply[2]
    assert client.call("GET", "/api/v1/hubs")["hubs"] == []


def test_database_of_schema_version_one_is_migrated_and_keeps_its_data(tmp_path: Path) -> None:
    data = tmp_path / "data"
    store = exchange.ExchangeStore(data)
    added = store.add_report(exchange.validate_report(report("hub-a", sig("old"))), NOW)
    store.hello(exchange.validate_hello(_hello("old")), NOW)
    # What the released version-1 schema looks like: no hub_status table, user_version 1.
    conn = sqlite3.connect(store.db_path)
    try:
        conn.execute("DROP TABLE hub_status")
        conn.execute("PRAGMA user_version = 1")
        conn.commit()
    finally:
        conn.close()
    reopened = exchange.ExchangeStore(data)
    assert reopened.schema_version == 2 and _user_version(reopened.db_path) == 2
    assert [p["id"] for p in reopened.list_problems(None)["problems"]] == [added["problem_id"]]
    assert {h["hub_id"] for h in reopened.list_hubs()["hubs"]} == {"hub-a", "hub-old"}
    reopened.hello(exchange.validate_hello(_hello("old", status={"cards_review": 3})), NOW)
    hubs = {h["hub_id"]: h for h in reopened.list_hubs()["hubs"]}
    assert hubs["hub-old"]["status"] == {"cards_review": 3} and hubs["hub-a"]["status"] is None
