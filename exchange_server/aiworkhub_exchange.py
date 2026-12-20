#!/usr/bin/env python3
"""AIWorkHub Exchange server, phase 1 (RM-2026-00070) plus the merge/confirm core of RM-2026-00071.

A standalone, standard-library-only app. Hubs say hello and report problems.
Reports that carry the same signature merge into one problem: the first report
creates it and every later one attaches as an evidence case. Problems are ranked
by the summed *measured* cost of their reports, and hubs confirm fixes once per
problem, hub and version. A token-gated JSON API and one server-rendered HTML
page with no JavaScript serve the data.

This file is deliberately NOT part of the aiworkhub Python package or the VS Code
extension, and it imports nothing from aiworkhub. Run it as:

    python exchange_server/aiworkhub_exchange.py --host H --port P --data DIR --token-file F

It makes no outbound network calls, spawns no subprocess and evaluates no input.
"""

from __future__ import annotations

import argparse
import base64
import binascii
import contextlib
import hmac
import html
import json
import math
import re
import sqlite3
import sys
import traceback
from collections.abc import Iterator, Mapping, Sequence
from datetime import datetime, timezone
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8765
DEFAULT_DATA_DIR = Path(__file__).resolve().parent / "data"
DB_FILENAME = "exchange.sqlite3"

MAX_BODY_BYTES = 256 * 1024
MAX_TOKEN_FILE_BYTES = 4096
MAX_QUERY_FIELDS = 16
MAX_ROUTE_ECHO_CHARS = 200
SQLITE_BUSY_TIMEOUT_SECONDS = 5.0
REQUEST_SOCKET_TIMEOUT_SECONDS = 30.0
BODY_DRAIN_CHUNK_BYTES = 64 * 1024
MAX_LISTED_PROBLEMS = 1000
MAX_LISTED_HUBS = 1000
MAX_CONFIRMATION_DETAILS = 50
CONFIRMATION_QUERY_CHUNK = 500

MAX_LABEL_CHARS = 200
MAX_TITLE_CHARS = 300
MAX_TOOL_CHARS = 200
MAX_KIND_CHARS = 64
MAX_SEVERITY_CHARS = 32
MAX_OPINION_CHARS = 8000
MAX_CONDITIONS = 64
MAX_CONDITION_KEY_CHARS = 128
MAX_CONDITION_VALUE_CHARS = 2048
MAX_RELATED_SIGNATURES = 32
MAX_MEASURED_VALUE = 1e15

PROBLEM_STATUSES = ("new", "pulled", "converted", "rejected", "fixed")
INITIAL_STATUS = PROBLEM_STATUSES[0]
FIXED_STATUS = "fixed"
VERDICTS = ("confirmed_fixed", "still_present", "not_observed")
MEASURED_FIELDS = ("occurrences", "window_seconds", "lost_seconds", "lost_tokens")
MEASURED_INTEGER_FIELDS = frozenset({"occurrences", "lost_tokens"})

SIGNATURE_RE = re.compile(r"[0-9a-f]{64}")
HUB_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,127}")
VERSION_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9.+_-]{0,63}")
PROBLEM_ID_RE = re.compile(r"[1-9][0-9]{0,17}")
PROBLEM_ACTION_RE = re.compile(r"/api/v1/problems/([^/]+)/(status|confirmations)")
CONTENT_LENGTH_RE = re.compile(r"[0-9]{1,12}")
# Printable ASCII without whitespace, so the token survives a header and a Basic password.
TOKEN_RE = re.compile(r"[\x21-\x7e]{16,4096}")
TOKEN_RULE = "16..4096 printable ASCII characters without whitespace"

AUTH_REALM_HEADER = 'Basic realm="AIWorkHub Exchange", charset="UTF-8"'
HTML_SECURITY_HEADERS = {
    "Content-Security-Policy": (
        "default-src 'none'; style-src 'unsafe-inline'; base-uri 'none'; "
        "form-action 'none'; frame-ancestors 'none'"
    ),
    "Referrer-Policy": "no-referrer",
    "X-Frame-Options": "DENY",
}


def _sql_in_list(values: Sequence[str]) -> str:
    return ", ".join(f"'{value}'" for value in values)


SCHEMA = f"""
CREATE TABLE IF NOT EXISTS hubs (
    hub_id TEXT PRIMARY KEY,
    label TEXT NOT NULL,
    version TEXT NOT NULL,
    last_seen TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS problems (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    signature TEXT NOT NULL UNIQUE,
    title TEXT NOT NULL,
    tool TEXT NOT NULL,
    kind TEXT NOT NULL,
    severity TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ({_sql_in_list(PROBLEM_STATUSES)})),
    fixed_in_version TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS problems_status ON problems(status);
CREATE TABLE IF NOT EXISTS reports (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    problem_id INTEGER NOT NULL REFERENCES problems(id),
    hub_id TEXT NOT NULL,
    version TEXT NOT NULL,
    conditions_json TEXT NOT NULL,
    measured_json TEXT,
    unmeasured INTEGER NOT NULL CHECK (unmeasured IN (0, 1)),
    lost_seconds REAL,
    lost_tokens INTEGER,
    related_signatures_json TEXT NOT NULL,
    opinion TEXT NOT NULL,
    created_at TEXT NOT NULL,
    CHECK (
        (unmeasured = 1 AND measured_json IS NULL
            AND lost_seconds IS NULL AND lost_tokens IS NULL)
        OR (unmeasured = 0 AND measured_json IS NOT NULL
            AND lost_seconds IS NOT NULL AND lost_tokens IS NOT NULL)
    )
);
CREATE INDEX IF NOT EXISTS reports_problem ON reports(problem_id);
CREATE TABLE IF NOT EXISTS confirmations (
    problem_id INTEGER NOT NULL REFERENCES problems(id),
    hub_id TEXT NOT NULL,
    version TEXT NOT NULL,
    verdict TEXT NOT NULL CHECK (verdict IN ({_sql_in_list(VERDICTS)})),
    created_at TEXT NOT NULL,
    UNIQUE (problem_id, hub_id, version)
);
"""


class TokenError(ValueError):
    """The access token is missing, unreadable or does not satisfy TOKEN_RULE."""


class RequestError(Exception):
    """A refusal: HTTP status, stable error code and a reason naming the cause."""

    def __init__(
        self,
        status: HTTPStatus,
        error: str,
        reason: str,
        headers: Mapping[str, str] | None = None,
    ) -> None:
        super().__init__(reason)
        self.status = status
        self.error = error
        self.reason = reason
        self.headers = dict(headers or {})


def _bad(reason: str) -> RequestError:
    return RequestError(HTTPStatus.BAD_REQUEST, "invalid_request", reason)


def _not_found(reason: str) -> RequestError:
    return RequestError(HTTPStatus.NOT_FOUND, "not_found", reason)


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


# --------------------------------------------------------------------------- validation


def _require_fields(
    payload: Any, allowed: Sequence[str], required: Sequence[str], where: str
) -> dict[str, Any]:
    if not isinstance(payload, dict):
        raise _bad(f"{where} must be a JSON object")
    unknown = sorted(set(payload) - set(allowed))
    if unknown:
        raise _bad(f"{where} has unknown field(s): {', '.join(unknown)[:MAX_ROUTE_ECHO_CHARS]}")
    missing = [name for name in required if name not in payload]
    if missing:
        raise _bad(f"{where} is missing field(s): {', '.join(missing)}")
    return payload


def _text(
    value: Any,
    name: str,
    max_chars: int,
    *,
    min_chars: int = 1,
    pattern: re.Pattern[str] | None = None,
) -> str:
    if not isinstance(value, str):
        raise _bad(f"{name} must be a string")
    if not min_chars <= len(value) <= max_chars:
        raise _bad(f"{name} must be {min_chars}..{max_chars} characters; got {len(value)}")
    if pattern is not None and pattern.fullmatch(value) is None:
        raise _bad(f"{name} has an invalid format")
    return value


def _choice(value: Any, name: str, choices: Sequence[str]) -> str:
    if not isinstance(value, str) or value not in choices:
        raise _bad(f"{name} must be one of: {', '.join(choices)}")
    return value


def _measure(value: Any, name: str, *, integer: bool) -> int | float:
    # bool is an int subclass, so it is refused explicitly.
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise _bad(f"{name} must be {'an integer' if integer else 'a number'}")
    if integer and not isinstance(value, int):
        raise _bad(f"{name} must be an integer")
    if isinstance(value, float) and not math.isfinite(value):
        raise _bad(f"{name} must be finite")
    if not 0 <= value <= MAX_MEASURED_VALUE:
        raise _bad(f"{name} must be between 0 and {MAX_MEASURED_VALUE:g}")
    return value


def _hub_id(value: Any) -> str:
    return _text(value, "hub_id", 128, pattern=HUB_ID_RE)


def _version(value: Any, name: str) -> str:
    return _text(value, name, 64, pattern=VERSION_RE)


def _signature(value: Any, name: str) -> str:
    return _text(value, name, 64, min_chars=64, pattern=SIGNATURE_RE)


def validate_hello(payload: Any) -> dict[str, str]:
    fields = ("hub_id", "label", "version")
    body = _require_fields(payload, fields, fields, "hello")
    return {
        "hub_id": _hub_id(body["hub_id"]),
        "label": _text(body["label"], "label", MAX_LABEL_CHARS),
        "version": _version(body["version"], "version"),
    }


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
REPORT_REQUIRED = REPORT_FIELDS[:8]


def _conditions(value: Any) -> dict[str, str]:
    if not isinstance(value, dict):
        raise _bad("conditions must be an object of string to string")
    if len(value) > MAX_CONDITIONS:
        raise _bad(f"conditions has {len(value)} entries; the limit is {MAX_CONDITIONS}")
    for key, item in value.items():
        label = f"conditions[{key[:40]!r}]"
        if not 1 <= len(key) <= MAX_CONDITION_KEY_CHARS:
            raise _bad(f"{label} key must be 1..{MAX_CONDITION_KEY_CHARS} characters")
        _text(item, label, MAX_CONDITION_VALUE_CHARS, min_chars=0)
    return dict(value)


def _measured(body: Mapping[str, Any]) -> dict[str, int | float] | None:
    if ("measured" in body) == ("unmeasured" in body):
        raise _bad("exactly one of measured or unmeasured: true is required")
    if "unmeasured" in body:
        if body["unmeasured"] is not True:
            raise _bad("unmeasured must be true when present")
        return None
    raw = _require_fields(body["measured"], MEASURED_FIELDS, MEASURED_FIELDS, "measured")
    return {
        name: _measure(raw[name], f"measured.{name}", integer=name in MEASURED_INTEGER_FIELDS)
        for name in MEASURED_FIELDS
    }


def _related(value: Any) -> list[str]:
    if not isinstance(value, list):
        raise _bad("related_signatures must be a list of signatures")
    if len(value) > MAX_RELATED_SIGNATURES:
        raise _bad(
            f"related_signatures has {len(value)} entries; the limit is {MAX_RELATED_SIGNATURES}"
        )
    seen: list[str] = []
    for index, item in enumerate(value):
        signature = _signature(item, f"related_signatures[{index}]")
        if signature not in seen:
            seen.append(signature)
    return seen


def validate_report(payload: Any) -> dict[str, Any]:
    body = _require_fields(payload, REPORT_FIELDS, REPORT_REQUIRED, "report")
    return {
        "hub_id": _hub_id(body["hub_id"]),
        "signature": _signature(body["signature"], "signature"),
        "title": _text(body["title"], "title", MAX_TITLE_CHARS),
        "tool": _text(body["tool"], "tool", MAX_TOOL_CHARS),
        "kind": _text(body["kind"], "kind", MAX_KIND_CHARS),
        "severity": _text(body["severity"], "severity", MAX_SEVERITY_CHARS),
        "aiworkhub_version": _version(body["aiworkhub_version"], "aiworkhub_version"),
        "conditions": _conditions(body["conditions"]),
        "measured": _measured(body),
        # Stored as the reporting model's opinion only; it never feeds ranking.
        "opinion": _text(body.get("opinion", ""), "opinion", MAX_OPINION_CHARS, min_chars=0),
        "related_signatures": _related(body.get("related_signatures", [])),
    }


def validate_status(payload: Any) -> dict[str, str | None]:
    body = _require_fields(payload, ("status", "fixed_in_version"), ("status",), "status change")
    status = _choice(body["status"], "status", PROBLEM_STATUSES)
    fixed_in_version = body.get("fixed_in_version")
    if fixed_in_version is not None:
        if status != FIXED_STATUS:
            raise _bad(f"fixed_in_version is only accepted with status {FIXED_STATUS}")
        fixed_in_version = _version(fixed_in_version, "fixed_in_version")
    return {"status": status, "fixed_in_version": fixed_in_version}


def validate_confirmation(payload: Any) -> dict[str, str]:
    fields = ("hub_id", "version", "verdict")
    body = _require_fields(payload, fields, fields, "confirmation")
    return {
        "hub_id": _hub_id(body["hub_id"]),
        "version": _version(body["version"], "version"),
        "verdict": _choice(body["verdict"], "verdict", VERDICTS),
    }


def _problem_id(raw: str) -> int:
    if PROBLEM_ID_RE.fullmatch(raw) is None:
        raise _not_found(f"problem id {raw[:40]!r} is not a positive integer")
    return int(raw)


# --------------------------------------------------------------------------- store


class ExchangeStore:
    """sqlite3 store under the --data directory.

    Concurrency choice: one short-lived connection per request, opened and
    closed inside a single store call, with the database in WAL mode and a busy
    timeout. Request threads are IO-bound; WAL lets readers run beside the one
    writer, and every write runs inside one BEGIN IMMEDIATE transaction, so the
    merge (insert-or-find the problem, then attach the report) is atomic across
    threads. No connection is shared between threads, so no Python lock exists.
    """

    def __init__(self, data_dir: Path) -> None:
        self.data_dir = Path(data_dir)
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.db_path = self.data_dir / DB_FILENAME
        with self._connect() as conn:
            mode = str(conn.execute("PRAGMA journal_mode=WAL").fetchone()[0]).lower()
            if mode != "wal":
                raise RuntimeError(f"sqlite refused WAL journal mode for {self.db_path}: {mode}")
            conn.executescript(SCHEMA)

    @contextlib.contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(
            self.db_path, timeout=SQLITE_BUSY_TIMEOUT_SECONDS, isolation_level=None
        )
        try:
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA foreign_keys=ON")
            # WAL + NORMAL never corrupts the database; a power loss can only drop the
            # last commits, and it avoids one fsync per request.
            conn.execute("PRAGMA synchronous=NORMAL")
            yield conn
        finally:
            conn.close()

    @contextlib.contextmanager
    def _write(self) -> Iterator[sqlite3.Connection]:
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                yield conn
            except BaseException:
                conn.execute("ROLLBACK")
                raise
            conn.execute("COMMIT")

    @staticmethod
    def _touch_hub(
        conn: sqlite3.Connection, hub_id: str, version: str, now: str, *, update_version: bool
    ) -> None:
        update = "version = excluded.version, " if update_version else ""
        conn.execute(
            "INSERT INTO hubs(hub_id, label, version, last_seen) VALUES (?, ?, ?, ?) "
            f"ON CONFLICT(hub_id) DO UPDATE SET {update}last_seen = excluded.last_seen",
            (hub_id, hub_id, version, now),
        )

    def hello(self, hub: Mapping[str, str], now: str) -> dict[str, str]:
        with self._write() as conn:
            conn.execute(
                "INSERT INTO hubs(hub_id, label, version, last_seen) VALUES (?, ?, ?, ?) "
                "ON CONFLICT(hub_id) DO UPDATE SET label = excluded.label, "
                "version = excluded.version, last_seen = excluded.last_seen",
                (hub["hub_id"], hub["label"], hub["version"], now),
            )
        return {**hub, "last_seen": now}

    def add_report(self, report: Mapping[str, Any], now: str) -> dict[str, Any]:
        measured = report["measured"]
        with self._write() as conn:
            self._touch_hub(
                conn, report["hub_id"], report["aiworkhub_version"], now, update_version=True
            )
            created = conn.execute(
                "INSERT INTO problems(signature, title, tool, kind, severity, status, "
                "created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(signature) DO NOTHING",
                (
                    report["signature"],
                    report["title"],
                    report["tool"],
                    report["kind"],
                    report["severity"],
                    INITIAL_STATUS,
                    now,
                    now,
                ),
            )
            merged = created.rowcount == 0
            problem_id = int(
                conn.execute(
                    "SELECT id FROM problems WHERE signature = ?", (report["signature"],)
                ).fetchone()[0]
            )
            if merged:
                conn.execute("UPDATE problems SET updated_at = ? WHERE id = ?", (now, problem_id))
            conn.execute(
                "INSERT INTO reports(problem_id, hub_id, version, conditions_json, measured_json, "
                "unmeasured, lost_seconds, lost_tokens, related_signatures_json, opinion, "
                "created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    problem_id,
                    report["hub_id"],
                    report["aiworkhub_version"],
                    json.dumps(report["conditions"], sort_keys=True),
                    None if measured is None else json.dumps(measured, sort_keys=True),
                    1 if measured is None else 0,
                    None if measured is None else float(measured["lost_seconds"]),
                    None if measured is None else int(measured["lost_tokens"]),
                    json.dumps(report["related_signatures"]),
                    report["opinion"],
                    now,
                ),
            )
        return {"problem_id": problem_id, "merged": merged}

    def set_status(self, problem_id: int, change: Mapping[str, Any], now: str) -> dict[str, Any]:
        with self._write() as conn:
            updated = conn.execute(
                "UPDATE problems SET status = ?, fixed_in_version = ?, updated_at = ? "
                "WHERE id = ?",
                (change["status"], change["fixed_in_version"], now, problem_id),
            )
            if updated.rowcount == 0:
                raise _not_found(f"problem {problem_id} does not exist")
        return {"problem_id": problem_id, **change}

    def confirm(
        self, problem_id: int, confirmation: Mapping[str, str], now: str
    ) -> dict[str, Any]:
        with self._write() as conn:
            if conn.execute("SELECT 1 FROM problems WHERE id = ?", (problem_id,)).fetchone() is None:
                raise _not_found(f"problem {problem_id} does not exist")
            self._touch_hub(
                conn, confirmation["hub_id"], confirmation["version"], now, update_version=False
            )
            conn.execute(
                "INSERT INTO confirmations(problem_id, hub_id, version, verdict, created_at) "
                "VALUES (?, ?, ?, ?, ?) ON CONFLICT(problem_id, hub_id, version) DO UPDATE SET "
                "verdict = excluded.verdict, created_at = excluded.created_at",
                (
                    problem_id,
                    confirmation["hub_id"],
                    confirmation["version"],
                    confirmation["verdict"],
                    now,
                ),
            )
            conn.execute("UPDATE problems SET updated_at = ? WHERE id = ?", (now, problem_id))
        return {"problem_id": problem_id, **confirmation}

    def list_hubs(self) -> dict[str, Any]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT hub_id, label, version, last_seen FROM hubs "
                "ORDER BY last_seen DESC, hub_id LIMIT ?",
                (MAX_LISTED_HUBS + 1,),
            ).fetchall()
        return {
            "hubs": [dict(row) for row in rows[:MAX_LISTED_HUBS]],
            "truncated": len(rows) > MAX_LISTED_HUBS,
        }

    def list_problems(self, status: str | None) -> dict[str, Any]:
        where = "WHERE p.status = ?" if status is not None else ""
        params: tuple[Any, ...] = (status,) if status is not None else ()
        # Ranking: problems with any measured report first, then summed measured
        # lost_seconds, summed measured lost_tokens, evidence count, oldest id.
        # TOTAL skips the NULL cost columns of unmeasured reports; opinion is never read.
        # TOTAL, not SUM: it returns a float and never raises "integer overflow" once the
        # summed lost_tokens pass 2**63-1. It yields 0.0 for no rows, so "unmeasured" is
        # keyed on n_measured == 0 below, never on a NULL sum.
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT p.id, p.signature, p.title, p.tool, p.kind, p.severity, p.status, "
                "p.fixed_in_version, p.created_at, p.updated_at, "
                "COUNT(r.id) AS n_evidence, COUNT(DISTINCT r.hub_id) AS n_hubs, "
                "COALESCE(SUM(r.unmeasured = 0), 0) AS n_measured, "
                "COALESCE(SUM(r.unmeasured = 1), 0) AS n_unmeasured, "
                "TOTAL(r.lost_seconds) AS sum_lost_seconds, "
                "TOTAL(r.lost_tokens) AS sum_lost_tokens "
                f"FROM problems p LEFT JOIN reports r ON r.problem_id = p.id {where} "
                "GROUP BY p.id ORDER BY n_measured = 0, sum_lost_seconds DESC, "
                "sum_lost_tokens DESC, n_evidence DESC, p.id LIMIT ?",
                (*params, MAX_LISTED_PROBLEMS + 1),
            ).fetchall()
            listed = rows[:MAX_LISTED_PROBLEMS]
            problems: dict[int, dict[str, Any]] = {}
            for row in listed:
                problems[int(row["id"])] = {
                    "id": int(row["id"]),
                    "signature": row["signature"],
                    "title": row["title"],
                    "tool": row["tool"],
                    "kind": row["kind"],
                    "severity": row["severity"],
                    "status": row["status"],
                    "fixed_in_version": row["fixed_in_version"],
                    "created_at": row["created_at"],
                    "updated_at": row["updated_at"],
                    "evidence_count": int(row["n_evidence"]),
                    "hub_count": int(row["n_hubs"]),
                    "measured_count": int(row["n_measured"]),
                    "unmeasured_count": int(row["n_unmeasured"]),
                    # No measured report: None (shown as "unmeasured"), never TOTAL's 0.0.
                    # lost_seconds is stored as REAL and stays a float; lost_tokens is an
                    # integer count, so its float TOTAL is rendered back as an int.
                    "lost_seconds": (
                        None if not row["n_measured"] else float(row["sum_lost_seconds"])
                    ),
                    "lost_tokens": (
                        None if not row["n_measured"] else int(round(row["sum_lost_tokens"]))
                    ),
                    "confirmations": {verdict: 0 for verdict in VERDICTS},
                    "confirmation_details": [],
                    "confirmation_details_truncated": False,
                }
            ids = list(problems)
            for start in range(0, len(ids), CONFIRMATION_QUERY_CHUNK):
                chunk = ids[start : start + CONFIRMATION_QUERY_CHUNK]
                marks = ", ".join("?" for _ in chunk)
                for row in conn.execute(
                    "SELECT problem_id, hub_id, version, verdict, created_at FROM confirmations "
                    f"WHERE problem_id IN ({marks}) ORDER BY problem_id, hub_id, version",
                    chunk,
                ):
                    problem = problems[int(row["problem_id"])]
                    problem["confirmations"][row["verdict"]] += 1
                    details = problem["confirmation_details"]
                    if len(details) < MAX_CONFIRMATION_DETAILS:
                        details.append({key: row[key] for key in row.keys() if key != "problem_id"})
                    else:
                        problem["confirmation_details_truncated"] = True
        return {
            "problems": list(problems.values()),
            "truncated": len(rows) > MAX_LISTED_PROBLEMS,
        }


# --------------------------------------------------------------------------- page


def _esc(value: Any) -> str:
    return html.escape("" if value is None else str(value), quote=True)


def _format_number(value: float | int) -> str:
    if isinstance(value, float) and not value.is_integer():
        return f"{value:.3f}".rstrip("0").rstrip(".")
    return str(int(value))


def _cost_text(problem: Mapping[str, Any]) -> str:
    if problem["lost_seconds"] is None:
        return "unmeasured"
    text = (
        f"{_format_number(problem['lost_seconds'])} s / "
        f"{_format_number(problem['lost_tokens'])} tokens"
    )
    if problem["unmeasured_count"]:
        text += f" (+{problem['unmeasured_count']} unmeasured)"
    return text


def _confirmation_html(problem: Mapping[str, Any]) -> str:
    counts = ", ".join(
        f"{_esc(verdict)}: {count}" for verdict, count in problem["confirmations"].items() if count
    )
    lines = [
        f"{_esc(item['hub_id'])}@{_esc(item['version'])}: {_esc(item['verdict'])}"
        for item in problem["confirmation_details"]
    ]
    if problem["confirmation_details_truncated"]:
        lines.append("&hellip;")
    if not lines:
        return '<span class="muted">none</span>'
    return f"<div>{counts}</div><div>{'<br>'.join(lines)}</div>"


def render_page(hubs: Mapping[str, Any], problems: Mapping[str, Any], now: str) -> str:
    hub_rows = "".join(
        "<tr>"
        f"<td>{_esc(hub['label'])}</td><td><code>{_esc(hub['hub_id'])}</code></td>"
        f"<td>{_esc(hub['version'])}</td><td>{_esc(hub['last_seen'])}</td>"
        "</tr>"
        for hub in hubs["hubs"]
    ) or '<tr><td colspan="4" class="muted">No hubs yet.</td></tr>'
    problem_rows = "".join(
        "<tr>"
        f'<td><code title="{_esc(p["signature"])}">{_esc(p["signature"][:12])}</code></td>'
        f"<td>{_esc(p['title'])}</td><td>{_esc(p['tool'])}</td>"
        f"<td>{_esc(p['evidence_count'])}</td><td>{_esc(p['hub_count'])}</td>"
        f"<td>{_esc(_cost_text(p))}</td><td>{_esc(p['status'])}</td>"
        f"<td>{_esc(p['fixed_in_version'] or '')}</td><td>{_confirmation_html(p)}</td>"
        "</tr>"
        for p in problems["problems"]
    ) or '<tr><td colspan="9" class="muted">No problems reported yet.</td></tr>'
    hubs_note = " (list truncated)" if hubs["truncated"] else ""
    problems_note = " (list truncated)" if problems["truncated"] else ""
    return (
        "<!DOCTYPE html>\n"
        '<html lang="en"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width, initial-scale=1">'
        "<title>AIWorkHub Exchange</title><style>"
        "body{font-family:system-ui,sans-serif;margin:1.5rem}"
        "table{border-collapse:collapse;width:100%;margin-bottom:2rem}"
        "th,td{border:1px solid #ccc;padding:.3rem .5rem;text-align:left;vertical-align:top}"
        "th{background:#f3f3f3}.muted{color:#777}"
        "</style></head><body>"
        "<h1>AIWorkHub Exchange</h1>"
        f'<p class="muted">Rendered {_esc(now)}. Problems are ranked by summed measured lost '
        "seconds, then lost tokens, then evidence count. Unmeasured reports are counted, "
        "never summed.</p>"
        f"<h2>Connected hubs ({len(hubs['hubs'])}){hubs_note}</h2>"
        "<table><thead><tr><th>Label</th><th>Hub</th><th>Version</th><th>Last seen</th>"
        f"</tr></thead><tbody>{hub_rows}</tbody></table>"
        f"<h2>Problems ({len(problems['problems'])}){problems_note}</h2>"
        "<table><thead><tr><th>Signature</th><th>Title</th><th>Tool</th><th>Evidence</th>"
        "<th>Hubs</th><th>Measured cost</th><th>Status</th><th>Fixed in</th>"
        f"<th>Confirmations</th></tr></thead><tbody>{problem_rows}</tbody></table>"
        "</body></html>\n"
    )


# --------------------------------------------------------------------------- HTTP


def token_matches(
    header_values: Sequence[str] | None, token: bytes, *, allow_basic: bool
) -> bool:
    """Accept exactly one Authorization header: Bearer <token>, or Basic with password = token
    only when allow_basic is set.

    A browser caches Basic credentials and re-sends them on cross-site requests, so
    Basic is ambient authority; callers allow it for safe (GET) requests only, which
    keeps a foreign page from driving state changes through a cached login (CSRF).
    """
    if not header_values or len(header_values) != 1:
        return False
    scheme, _, credentials = header_values[0].strip().partition(" ")
    credentials = credentials.strip()
    try:
        credential_bytes = credentials.encode("ascii")
    except UnicodeEncodeError:
        return False
    scheme = scheme.lower()
    if scheme == "bearer":
        return hmac.compare_digest(credential_bytes, token)
    if scheme == "basic" and allow_basic:
        try:
            decoded = base64.b64decode(credential_bytes, validate=True)
        except (binascii.Error, ValueError):
            return False
        _user, separator, password = decoded.partition(b":")
        return bool(separator) and hmac.compare_digest(password, token)
    return False


def _reject_constant(name: str) -> Any:
    raise ValueError(f"non-finite number {name} is not allowed")


class ExchangeRequestHandler(BaseHTTPRequestHandler):
    server_version = "AIWorkHubExchange/1"
    sys_version = ""
    timeout = REQUEST_SOCKET_TIMEOUT_SECONDS
    server: ExchangeServer

    def do_GET(self) -> None:  # noqa: N802 - http.server naming
        self._dispatch("GET")

    def do_POST(self) -> None:  # noqa: N802 - http.server naming
        self._dispatch("POST")

    # Every other method still passes the token gate first and then answers 404,
    # instead of http.server's unauthenticated 501.
    def do_HEAD(self) -> None:  # noqa: N802 - http.server naming
        self._dispatch("HEAD")

    def do_PUT(self) -> None:  # noqa: N802 - http.server naming
        self._dispatch("PUT")

    def do_PATCH(self) -> None:  # noqa: N802 - http.server naming
        self._dispatch("PATCH")

    def do_DELETE(self) -> None:  # noqa: N802 - http.server naming
        self._dispatch("DELETE")

    def do_OPTIONS(self) -> None:  # noqa: N802 - http.server naming
        self._dispatch("OPTIONS")

    # -- dispatch

    def _dispatch(self, method: str) -> None:
        self._body_consumed = False
        self._responded = False
        try:
            self._route(method)
        except RequestError as exc:
            self._discard_body()
            self._send_error(exc)
        except Exception:  # noqa: BLE001 - answer 500, log the cause, keep serving
            sys.stderr.write(traceback.format_exc())
            self._discard_body()
            self._send_error(
                RequestError(
                    HTTPStatus.INTERNAL_SERVER_ERROR,
                    "internal_error",
                    "internal server error; the server log names the cause",
                )
            )

    def _route(self, method: str) -> None:
        # Basic is accepted for GET only: a browser re-sends cached Basic credentials
        # cross-site, so every state-changing method requires an explicit Bearer header.
        allow_basic = method == "GET"
        if not token_matches(
            self.headers.get_all("Authorization"), self.server.token, allow_basic=allow_basic
        ):
            reason = (
                "a valid token is required: 'Authorization: Bearer <token>' or HTTP Basic "
                "with password = token; tokens in the query string are never accepted"
                if allow_basic
                else f"{method[:MAX_ROUTE_ECHO_CHARS]} requires 'Authorization: Bearer <token>'; "
                "HTTP Basic is accepted for GET only and tokens in the query string are "
                "never accepted"
            )
            raise RequestError(
                HTTPStatus.UNAUTHORIZED,
                "unauthorized",
                reason,
                {"WWW-Authenticate": AUTH_REALM_HEADER},
            )
        parts = urlsplit(self.path)
        route = parts.path
        try:
            query = parse_qs(parts.query, keep_blank_values=True, max_num_fields=MAX_QUERY_FIELDS)
        except ValueError as exc:
            raise _bad(f"invalid query string: {exc}") from None
        store = self.server.store
        if method == "GET" and route == "/":
            self._only_query(query, ())
            now = _utc_now()
            page = render_page(store.list_hubs(), store.list_problems(None), now)
            self._send(HTTPStatus.OK, "text/html; charset=utf-8", page.encode("utf-8"),
                       HTML_SECURITY_HEADERS)
        elif method == "GET" and route == "/api/v1/problems":
            self._only_query(query, ("status",))
            status = None
            if "status" in query:
                values = query["status"]
                if len(values) != 1:
                    raise _bad("status may be given once")
                status = _choice(values[0], "status", PROBLEM_STATUSES)
            self._send_json(HTTPStatus.OK, store.list_problems(status))
        elif method == "GET" and route == "/api/v1/hubs":
            self._only_query(query, ())
            self._send_json(HTTPStatus.OK, store.list_hubs())
        elif method == "POST" and route == "/api/v1/hello":
            self._only_query(query, ())
            hub = validate_hello(self._read_json())
            self._send_json(HTTPStatus.OK, store.hello(hub, _utc_now()))
        elif method == "POST" and route == "/api/v1/reports":
            self._only_query(query, ())
            report = validate_report(self._read_json())
            self._send_json(HTTPStatus.OK, store.add_report(report, _utc_now()))
        elif method == "POST" and (match := PROBLEM_ACTION_RE.fullmatch(route)):
            self._only_query(query, ())
            problem_id = _problem_id(match.group(1))
            payload = self._read_json()
            if match.group(2) == "status":
                reply = store.set_status(problem_id, validate_status(payload), _utc_now())
            else:
                reply = store.confirm(problem_id, validate_confirmation(payload), _utc_now())
            self._send_json(HTTPStatus.OK, reply)
        else:
            raise _not_found(f"no route for {method} {route[:MAX_ROUTE_ECHO_CHARS]}")

    @staticmethod
    def _only_query(query: Mapping[str, Any], allowed: Sequence[str]) -> None:
        unknown = sorted(set(query) - set(allowed))
        if unknown:
            raise _bad(
                "unknown query parameter(s): "
                f"{', '.join(unknown)[:MAX_ROUTE_ECHO_CHARS]}; tokens are never accepted there"
            )

    # -- request body

    def _read_json(self) -> Any:
        if self.headers.get("Transfer-Encoding") is not None:
            raise RequestError(
                HTTPStatus.LENGTH_REQUIRED,
                "length_required",
                "Transfer-Encoding is not supported; send a Content-Length",
            )
        lengths = self.headers.get_all("Content-Length") or []
        if not lengths:
            raise RequestError(
                HTTPStatus.LENGTH_REQUIRED, "length_required", "Content-Length is required"
            )
        if len(lengths) != 1 or CONTENT_LENGTH_RE.fullmatch(lengths[0].strip()) is None:
            raise _bad("Content-Length must be one non-negative integer")
        length = int(lengths[0].strip())
        if length > MAX_BODY_BYTES:
            raise RequestError(
                HTTPStatus.REQUEST_ENTITY_TOO_LARGE,
                "payload_too_large",
                f"request body is {length} bytes; the limit is {MAX_BODY_BYTES}",
            )
        # Defense in depth against cross-site form posts: a browser form can only send
        # urlencoded, multipart or text/plain bodies, so anything but application/json
        # (parameters such as charset allowed) is refused, a missing Content-Type too.
        content_type = self.headers.get("Content-Type") or ""
        media_type = content_type.split(";", 1)[0].strip().lower()
        if media_type != "application/json":
            raise RequestError(
                HTTPStatus.UNSUPPORTED_MEDIA_TYPE,
                "unsupported_media_type",
                f"Content-Type must be application/json, got "
                f"{content_type[:MAX_ROUTE_ECHO_CHARS]!r}",
            )
        self._body_consumed = True
        body = self.rfile.read(length)
        if len(body) != length:
            self.close_connection = True
            raise _bad(f"request body ended after {len(body)} of {length} bytes")
        try:
            return json.loads(body.decode("utf-8"), parse_constant=_reject_constant)
        except UnicodeDecodeError:
            raise _bad("request body is not UTF-8") from None
        except RecursionError:
            raise _bad("malformed JSON: nested too deeply") from None
        except ValueError as exc:
            raise _bad(f"malformed JSON: {exc}") from None

    def _discard_body(self) -> None:
        """Drain an unread body within the cap so the reply is not lost to a TCP reset."""
        if self._body_consumed:
            return
        self._body_consumed = True
        lengths = self.headers.get_all("Content-Length") or []
        if self.headers.get("Transfer-Encoding") is not None or len(lengths) > 1:
            self.close_connection = True
            return
        if not lengths:
            return
        raw = lengths[0].strip()
        if CONTENT_LENGTH_RE.fullmatch(raw) is None or int(raw) > MAX_BODY_BYTES:
            self.close_connection = True
            return
        remaining = int(raw)
        while remaining > 0:
            chunk = self.rfile.read(min(remaining, BODY_DRAIN_CHUNK_BYTES))
            if not chunk:
                self.close_connection = True
                return
            remaining -= len(chunk)

    # -- responses

    def _send(
        self,
        status: HTTPStatus,
        content_type: str,
        body: bytes,
        headers: Mapping[str, str] | None = None,
    ) -> None:
        self._responded = True
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        for name, value in (headers or {}).items():
            self.send_header(name, value)
        if self.close_connection:
            self.send_header("Connection", "close")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _send_json(
        self, status: HTTPStatus, payload: Any, headers: Mapping[str, str] | None = None
    ) -> None:
        body = json.dumps(payload, sort_keys=True, ensure_ascii=True).encode("ascii")
        self._send(status, "application/json", body, headers)

    def _send_error(self, exc: RequestError) -> None:
        if self._responded:
            self.close_connection = True
            return
        self._send_json(
            exc.status,
            {"error": exc.error, "reason": exc.reason, "status": int(exc.status)},
            exc.headers,
        )

    # -- logging: never echo headers or the query string

    def log_request(self, code: int | str = "-", size: int | str = "-") -> None:
        if self.server.access_log:
            path = urlsplit(getattr(self, "path", "")).path[:MAX_ROUTE_ECHO_CHARS]
            status = getattr(code, "value", code)
            sys.stderr.write(
                f"{self.address_string()} [{_utc_now()}] {self.command} {path} {status}\n"
            )

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002 - base signature
        if self.server.access_log:
            # The template only: http.server's arguments can echo the raw request line.
            sys.stderr.write(f"{self.address_string()} [{_utc_now()}] http.server: {format}\n")


class ExchangeServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(
        self,
        address: tuple[str, int],
        store: ExchangeStore,
        token: str,
        *,
        access_log: bool,
    ) -> None:
        self.token = validate_token(token).encode("ascii")
        self.store = store
        self.access_log = access_log
        super().__init__(address, ExchangeRequestHandler)


# --------------------------------------------------------------------------- startup


def validate_token(token: Any) -> str:
    if not isinstance(token, str) or not token:
        raise TokenError("the access token is empty or missing")
    if TOKEN_RE.fullmatch(token) is None:
        raise TokenError(f"the access token must be {TOKEN_RULE}; got {len(token)} characters")
    return token


def load_token(path: Path | None) -> str:
    if path is None:
        raise TokenError("no --token-file was given")
    try:
        with Path(path).open("rb") as handle:
            raw = handle.read(MAX_TOKEN_FILE_BYTES + 1)
    except OSError as exc:
        raise TokenError(f"cannot read token file {path}: {exc.strerror or exc}") from None
    if len(raw) > MAX_TOKEN_FILE_BYTES:
        raise TokenError(f"token file {path} exceeds {MAX_TOKEN_FILE_BYTES} bytes")
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise TokenError(f"token file {path} is not UTF-8") from None
    token = text.strip()
    if not token:
        raise TokenError(f"token file {path} is empty")
    return validate_token(token)


def build_server(
    host: str, port: int, data_dir: Path, token: str, *, access_log: bool = False
) -> ExchangeServer:
    """Validate the token, open the store and bind; serve with serve_forever()."""
    validate_token(token)
    return ExchangeServer((host, port), ExchangeStore(Path(data_dir)), token,
                          access_log=access_log)


def _port(value: str) -> int:
    try:
        port = int(value)
    except ValueError:
        raise argparse.ArgumentTypeError(f"port must be an integer; got {value!r}") from None
    if not 0 <= port <= 65535:
        raise argparse.ArgumentTypeError(f"port must be 0..65535; got {port}")
    return port


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="aiworkhub_exchange",
        description="AIWorkHub Exchange server: merged hub problem reports behind a token.",
    )
    parser.add_argument(
        "--host",
        default=DEFAULT_HOST,
        help="bind address (default 127.0.0.1, loopback only); pass a LAN address or "
        "0.0.0.0 explicitly to serve the LAN",
    )
    parser.add_argument("--port", type=_port, default=DEFAULT_PORT, help="TCP port (default 8765)")
    parser.add_argument(
        "--data",
        type=Path,
        default=DEFAULT_DATA_DIR,
        help="directory for the sqlite store (default: exchange_server/data/)",
    )
    parser.add_argument(
        "--token-file",
        type=Path,
        required=True,
        help="file holding the shared access token; the server refuses to start without it",
    )
    parser.add_argument("--quiet", action="store_true", help="disable the access log")
    return parser.parse_args(argv)


def main(argv: Sequence[str] | None = None) -> int:
    args = parse_args(argv)
    try:
        token = load_token(args.token_file)
    except TokenError as exc:
        print(f"aiworkhub_exchange: refusing to start: {exc}", file=sys.stderr)
        return 2
    try:
        server = build_server(args.host, args.port, args.data, token, access_log=not args.quiet)
    except (OSError, sqlite3.Error, RuntimeError) as exc:
        print(f"aiworkhub_exchange: cannot start: {exc}", file=sys.stderr)
        return 1
    host, port = server.server_address[:2]
    print(f"aiworkhub_exchange: serving http://{host}:{port}/", file=sys.stderr)
    with server:
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            print("aiworkhub_exchange: stopped", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
