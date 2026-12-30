#!/usr/bin/env python3
"""AIWorkHub Exchange server, phase 1 (RM-2026-00070) plus the merge/confirm core of RM-2026-00071.

A standalone, standard-library-only app. Hubs say hello and report problems.
Reports that carry the same signature merge into one problem: the first report
creates it and every later one attaches as an evidence case. Problems are ranked
by the summed *measured* cost of their reports, and hubs confirm fixes once per
problem, hub and version. Hubs use a JSON API behind `Authorization: Bearer <token>`;
people sign in with a username and password (session cookie) to one server-rendered
HTML dashboard with no JavaScript.

This file is deliberately NOT part of the aiworkhub Python package or the VS Code
extension, and it imports nothing from aiworkhub. Run it as:

    python exchange_server/aiworkhub_exchange.py --host H --port P --data DIR --token-file F
    python exchange_server/aiworkhub_exchange.py set-password USERNAME [--data DIR]

It makes no outbound network calls, spawns no subprocess and evaluates no input.
"""

from __future__ import annotations

import argparse
import contextlib
import getpass
import hashlib
import hmac
import html
import json
import math
import os
import re
import secrets
import sqlite3
import sys
import threading
import time
import traceback
from collections.abc import Iterator, Mapping, Sequence
from datetime import datetime, timedelta, timezone
from http import HTTPStatus
from http.cookies import CookieError, SimpleCookie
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
DEFAULT_PAGE_LIMIT = 100
MAX_PAGE_LIMIT = 500
MAX_PAGE_OFFSET = 1_000_000_000
PAGE_NUMBER_RE = re.compile(r"[0-9]{1,10}")
MAX_LISTED_HUBS = 1000
MAX_CONFIRMATION_DETAILS = 50
CONFIRMATION_QUERY_CHUNK = 500
MAX_EVIDENCE_CASES = 200
MAX_RELATED_PROBLEMS = 100
MAX_VERSION_ROWS = 5000
MAX_VERSION_HISTORY_ROWS = 200
# A version whose summed measured occurrences are below this is shown as insufficient.
MIN_VERSION_OCCURRENCES = 5
# Connection cap: request threads are IO-bound, so the default scales with the core count.
CONNECTIONS_PER_CPU = 4
MIN_MAX_CONNECTIONS = 8
MAX_CONNECTIONS_LIMIT = 4096
BUSY_REPLY_TIMEOUT_SECONDS = 1.0
BUSY_DRAIN_TIMEOUT_SECONDS = 0.05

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
VERDICT_CONFIRMED_FIXED = VERDICTS[0]
VERDICT_STILL_PRESENT = VERDICTS[1]
# A fixed problem that a hub still sees at or after its fix version goes back to this.
REOPENED_STATUS = PROBLEM_STATUSES[0]
MEASURED_FIELDS = ("occurrences", "window_seconds", "lost_seconds", "lost_tokens")
MEASURED_INTEGER_FIELDS = frozenset({"occurrences", "lost_tokens"})

SIGNATURE_RE = re.compile(r"[0-9a-f]{64}")
HUB_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,127}")
VERSION_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9.+_-]{0,63}")
PROBLEM_ID_RE = re.compile(r"[1-9][0-9]{0,17}")
PROBLEM_ACTION_RE = re.compile(r"/api/v1/problems/([^/]+)/(status|confirmations)")
PROBLEM_DETAIL_RE = re.compile(r"/api/v1/problems/([^/]+)")
PROBLEM_PAGE_RE = re.compile(r"/problems/([^/]+)")
# X.Y.Z only: the one version shape that can be compared as a tuple of integers.
SEMVER_RE = re.compile(r"[0-9]{1,9}\.[0-9]{1,9}\.[0-9]{1,9}")
CONTENT_LENGTH_RE = re.compile(r"[0-9]{1,12}")
# Printable ASCII without whitespace, so the token survives an Authorization header.
TOKEN_RE = re.compile(r"[\x21-\x7e]{16,4096}")
TOKEN_RULE = "16..4096 printable ASCII characters without whitespace"

# A Bearer challenge: a Basic one would make browsers pop up a login dialog.
AUTH_CHALLENGE_HEADER = 'Bearer realm="AIWorkHub Exchange"'
HTML_SECURITY_HEADERS = {
    "Content-Security-Policy": (
        "default-src 'none'; style-src 'unsafe-inline'; form-action 'self'; "
        "frame-ancestors 'none'"
    ),
    "Referrer-Policy": "no-referrer",
    "X-Frame-Options": "DENY",
}

# Browser login: accounts in <data>/users.json, sessions in memory only.
USERS_FILENAME = "users.json"
MAX_USERS_FILE_BYTES = 1024 * 1024
USERNAME_MAX_CHARS = 64
USERNAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._@-]{0,63}")
USERNAME_RULE = (
    "1..64 characters of letters, digits, '.', '_', '@' or '-', "
    "starting with a letter or digit"
)
MIN_PASSWORD_CHARS = 8
MAX_PASSWORD_CHARS = 1024
PBKDF2_ITERATIONS = 600_000
MAX_PBKDF2_ITERATIONS = 10_000_000
PBKDF2_SALT_BYTES = 16
SALT_HEX_RE = re.compile(r"[0-9a-f]{32,128}")
HASH_HEX_RE = re.compile(r"[0-9a-f]{64}")
SESSION_COOKIE = "aiwh_session"
SESSION_VALUE_RE = re.compile(r"[A-Za-z0-9_-]{43}")  # secrets.token_urlsafe(32)
SESSION_MAX_AGE_SECONDS = 604800
MAX_SESSIONS = 4096
LOGIN_FAILURE_LIMIT = 5
LOGIN_WINDOW_SECONDS = 15 * 60
LOGIN_LOCK_SECONDS = 15 * 60
MAX_THROTTLED_ADDRESSES = 4096
MAX_FORM_BYTES = 8 * 1024
MAX_FORM_FIELDS = 8
LOGIN_FAILED_MESSAGE = "wrong username or password"
SET_PASSWORD_COMMAND = (
    "python exchange_server/aiworkhub_exchange.py set-password <username> [--data DIR]"
)
ACCOUNTS_PRESENT = "present"
ACCOUNTS_MISSING = "missing"
ACCOUNTS_UNREADABLE = "unreadable"

STATUS_FILTER_OPEN = "open"
# "all" and the closed statuses were pages once: an old bookmark shows the open problems.
STATUS_FILTERS = (STATUS_FILTER_OPEN, *PROBLEM_STATUSES, "all")
DECLINED_STATUS = "rejected"
# A closed problem is not on the page, and is deleted once no hub reported it this long.
CLOSED_RETENTION_DAYS = 30
OPEN_STATUSES = ("new", "pulled", "converted")
SEVERITY_CHIP_CLASSES = {
    "critical": "sev-critical",
    "blocker": "sev-critical",
    "high": "sev-high",
    "major": "sev-high",
    "medium": "sev-medium",
    "moderate": "sev-medium",
    "low": "sev-low",
    "minor": "sev-low",
    "info": "sev-info",
}

# Words people read for the stored statuses. URLs, the API and the ?status= filter keep the
# stored words; only the pages show these.
STATUS_WORDS = {
    "new": "New",
    "pulled": "Received",
    "converted": "In work",
    "fixed": "Fixed",
    "rejected": "Declined",
}
# The four steps of a problem's life, in order; "rejected" is a side exit, not a step.
STATUS_STEPS = ("new", "pulled", "converted", "fixed")
STATUS_PILL_ORDER = (STATUS_FILTER_OPEN, *OPEN_STATUSES)
STATUS_PILL_WORDS = {STATUS_FILTER_OPEN: "Open", **STATUS_WORDS}
# Only these severities have an edge colour in the stylesheet; any other gets none.
SEVERITY_EDGE_CLASSES = {
    "sev-critical": "edge-critical",
    "sev-high": "edge-high",
    "sev-medium": "edge-medium",
    "sev-low": "edge-low",
}
# A hub is Online when last seen within 15 minutes (inclusive), Idle within 24 hours
# (inclusive), Offline later or when the time cannot be read.
HUB_ONLINE_SECONDS = 15 * 60
HUB_IDLE_SECONDS = 24 * 60 * 60
HUB_STATES = {"on": "Online", "idle": "Idle", "off": "Offline"}
HUB_OLD_VERSION_HINT = "A newer version is in use on another hub"
# Stored verdict -> (word for people, CSS class).
VERDICT_WORDS = {
    "confirmed_fixed": ("Works", "ok"),
    "still_present": ("Still happens", "bad"),
    "not_observed": ("Not seen", "na"),
}
TOP_TABS = (("/", "Problems"), ("/versions", "Versions"))
# As often as a hub sends its counts (exchange_sync.EXCHANGE_SYNC_POLL_SECONDS).
REFRESH_SECONDS = 30

LOGO_SVG = (
    '<svg class="logo" viewBox="0 0 256 256" aria-hidden="true"><g fill="none" '
    'stroke="currentColor" stroke-width="17" stroke-linecap="round" stroke-linejoin="round">'
    '<path d="M128 34 73 69v44m55-79 55 35v44"/>'
    '<path d="m73 113-31 19v65l54 32 49-28m38-88 31 19v65l-54 32-53-31"/>'
    '<path d="M128 92v59m0 0-32-19-24 14v34l28 16m28-45 32-19 25 14v34l-25 16-32-19"/></g>'
    '<g fill="var(--node)"><circle cx="128" cy="34" r="14"/><circle cx="73" cy="113" r="14"/>'
    '<circle cx="183" cy="113" r="14"/><circle cx="42" cy="197" r="14"/>'
    '<circle cx="214" cy="197" r="14"/></g></svg>'
)

# Inline CSS only (no fonts, CDN or script), so the page works offline under the CSP.
# Colour pairs meet WCAG AA in both the light and the dark scheme. The last three rules
# (.notice) style the sign-in notices; the approved design has no rule for them.
PAGE_CSS = (
    ":root{color-scheme:light dark;--bg:#f3f6f8;--glow:#c9f3ec;--panel:#fff;--sunk:#f3f6f8;"
    "--text:#0c1a26;--muted:#526170;--line:#dde4ea;--field:#718093;--accent:#0b7a70;"
    "--accent-soft:#d8f3ef;--on-accent:#fff;--node:#0ea5b7;"
    "--shadow:0 1px 2px rgb(12 26 38/.06),0 8px 24px -12px rgb(12 26 38/.18);"
    "--crit-bg:#fde2e4;--crit:#8a0c1e;--crit-line:#d3344b;--high-bg:#ffe6d1;--high:#7f3500;"
    "--high-line:#e07b28;--med-bg:#fff1bf;--med:#5f4500;--med-line:#d9ac17;--low-bg:#e1efff;"
    "--low:#0b4a8a;--low-line:#5b9bdc;--info-bg:#efe7fb;--info:#4f2a8a;--other-bg:#eceff3;"
    "--other:#363f4a;--ok-bg:#dcf3e2;--ok:#11552a;--ok-line:#1f9d55;--idle:#d9ac17;"
    "--off:#9aa7b4}\n"
    "@media (prefers-color-scheme:dark){:root{--bg:#07111f;--glow:#0c3a44;--panel:#0e1c2d;"
    "--sunk:#0a1626;--text:#e8f0f6;--muted:#9fb1c1;--line:#1d3247;--field:#6f8598;"
    "--accent:#2dd4bf;--accent-soft:#0f3a3d;--on-accent:#04231f;--node:#a5f3fc;"
    "--shadow:0 1px 2px rgb(0 0 0/.4),0 12px 32px -16px rgb(0 0 0/.7);"
    "--crit-bg:#4b141c;--crit:#ffb8c1;--crit-line:#f0566c;--high-bg:#4a2810;--high:#ffc896;"
    "--high-line:#f2954a;--med-bg:#3d3310;--med:#f3d778;--med-line:#e3bd3c;--low-bg:#112f4e;"
    "--low:#a6d0ff;--low-line:#5b9bdc;--info-bg:#2f2147;--info:#d6c2ff;--other-bg:#1c2b3b;"
    "--other:#cdd4dc;--ok-bg:#123620;--ok:#97e3ae;--ok-line:#3ecb7a;--idle:#e3bd3c;"
    "--off:#5d7285}}\n"
    "*{box-sizing:border-box}\n"
    "body{margin:0;min-height:100vh;color:var(--text);"
    "background:radial-gradient(60rem 26rem at 78% -10rem,var(--glow),transparent 70%) "
    "no-repeat,var(--bg);"
    "font:15px/1.5 system-ui,-apple-system,'Segoe UI Variable Text','Segoe UI',Roboto,"
    "'Helvetica Neue',Arial,sans-serif}\n"
    "a{color:var(--accent);text-decoration-thickness:1px;text-underline-offset:3px}\n"
    "a:focus-visible,button:focus-visible,input:focus-visible"
    "{outline:3px solid var(--accent);outline-offset:2px;border-radius:6px}\n"
    "code,pre{font-family:ui-monospace,SFMono-Regular,Menlo,Consolas,'Liberation Mono',"
    "monospace;font-size:.86em}\n"
    "h2{margin:0;font-size:1.1rem;font-weight:650;letter-spacing:-.01em}\n"
    "ul,ol,dl{margin:0;padding:0;list-style:none}\n"
    ".muted{color:var(--muted)}.small{font-size:.83rem}.nowrap{white-space:nowrap}\n"
    ".top{position:sticky;top:0;z-index:1;background:var(--panel);"
    "border-bottom:1px solid var(--line)}\n"
    ".top-in{max-width:1280px;margin:0 auto;padding:0 1.5rem;min-height:3.75rem;"
    "display:flex;flex-wrap:wrap;align-items:center;gap:0 1.75rem}\n"
    ".brand{display:flex;align-items:center;gap:.6rem;margin:0;font-size:1.1rem;"
    "font-weight:500;letter-spacing:-.015em}\n"
    ".brand b{font-weight:750;color:var(--accent)}\n"
    ".logo{width:2rem;height:2rem;color:var(--accent);flex:none}\n"
    ".tabs{display:flex;gap:1.25rem;align-self:stretch}\n"
    ".tabs a{display:flex;align-items:center;padding:.5rem .1rem;color:var(--muted);"
    "text-decoration:none;font-weight:600;border-bottom:2px solid transparent;"
    "border-top:2px solid transparent}\n"
    ".tabs a:hover{color:var(--text)}\n"
    ".tabs a[aria-current=page]{color:var(--text);border-bottom-color:var(--accent)}\n"
    ".who{display:flex;align-items:center;gap:.65rem;margin-left:auto;color:var(--muted);"
    "font-size:.9rem}\n"
    ".who strong{color:var(--text)}.who form{margin:0 0 0 .35rem}\n"
    ".avatar{display:grid;place-items:center;width:1.9rem;height:1.9rem;border-radius:50%;"
    "background:var(--accent-soft);color:var(--accent);font-weight:700;font-size:.85rem}\n"
    ".btn{font:inherit;font-weight:600;cursor:pointer;border-radius:9px;padding:.38rem .85rem;"
    "border:1px solid var(--line);background:transparent;color:var(--text)}\n"
    ".btn:hover{border-color:var(--field)}\n"
    ".btn-primary{width:100%;margin-top:1.4rem;padding:.7rem 1rem;background:var(--accent);"
    "border-color:var(--accent);color:var(--on-accent)}\n"
    ".btn-primary:hover{border-color:var(--accent);filter:brightness(1.08)}\n"
    "main{max-width:1280px;margin:0 auto;padding:1.75rem 1.5rem}\n"
    "main.narrow{max-width:980px}\n"
    ".tiles{display:grid;grid-template-columns:repeat(auto-fit,minmax(min(100%,12.5rem),1fr));"
    "gap:1rem;margin-bottom:1.25rem}\n"
    ".tile,.panel,.card{background:var(--panel);border:1px solid var(--line);"
    "border-radius:16px;box-shadow:var(--shadow)}\n"
    ".tile{padding:1.05rem 1.2rem}\n"
    ".tile-label{color:var(--muted);font-size:.85rem;font-weight:600}\n"
    ".tile-value{font-size:1.75rem;font-weight:680;line-height:1.2;letter-spacing:-.02em;"
    "margin:.3rem 0 .25rem;overflow-wrap:anywhere}\n"
    ".tile-note{color:var(--muted);font-size:.82rem}\n"
    ".cols{display:grid;grid-template-columns:minmax(0,1fr) 21.5rem;gap:1.25rem;"
    "align-items:start}\n"
    ".panel{padding:1.2rem 1.3rem;margin-bottom:1.25rem}\n"
    ".panel-head{display:flex;flex-wrap:wrap;align-items:baseline;"
    "justify-content:space-between;gap:.25rem 1rem;margin-bottom:.9rem}\n"
    ".pills{display:flex;flex-wrap:wrap;gap:.4rem;margin-bottom:.9rem}\n"
    ".pill{display:inline-flex;align-items:center;gap:.45rem;padding:.28rem .8rem;"
    "border-radius:999px;border:1px solid var(--line);color:var(--text);text-decoration:none;"
    "font-size:.87rem;font-weight:550}\n"
    ".pill span{color:var(--muted);font-variant-numeric:tabular-nums}\n"
    ".pill:hover{border-color:var(--field)}\n"
    ".pill[aria-current=page]{background:var(--accent);border-color:var(--accent);"
    "color:var(--on-accent)}\n"
    ".pill[aria-current=page] span{color:inherit}\n"
    ".pager{justify-content:flex-end;margin:.9rem 0 .5rem}\n"
    ".problem{position:relative;display:grid;grid-template-columns:minmax(0,1fr) 9.5rem 9.5rem;"
    "gap:.35rem 1.5rem;align-items:center;padding:.95rem .25rem .95rem 1.1rem;"
    "border-top:1px solid var(--line)}\n"
    ".problem::before{content:'';position:absolute;left:0;top:.95rem;bottom:.95rem;width:4px;"
    "border-radius:4px;background:var(--off)}\n"
    ".edge-critical::before{background:var(--crit-line)}"
    ".edge-high::before{background:var(--high-line)}"
    ".edge-medium::before{background:var(--med-line)}"
    ".edge-low::before{background:var(--low-line)}\n"
    ".p-title{font-weight:600;line-height:1.4;overflow-wrap:anywhere}\n"
    ".p-title a{color:inherit;text-decoration:none}\n"
    ".p-title a:hover{color:var(--accent);text-decoration:underline}\n"
    ".p-meta{display:flex;flex-wrap:wrap;align-items:center;gap:.3rem .65rem;margin-top:.35rem;"
    "color:var(--muted);font-size:.85rem}\n"
    ".p-meta code{overflow-wrap:anywhere}\n"
    ".p-cost,.p-side{display:grid;gap:.3rem;justify-items:start}\n"
    ".p-cost strong{font-weight:650;font-variant-numeric:tabular-nums}\n"
    ".meter{display:block;width:100%;height:6px;border-radius:4px;background:var(--other-bg);"
    "overflow:hidden}\n"
    ".meter i{display:block;height:100%;min-width:3px;border-radius:0 4px 4px 0;"
    "background:var(--accent)}\n"
    ".meter-none{background:repeating-linear-gradient(90deg,var(--line) 0 6px,transparent 6px 10px)}\n"
    ".chip{display:inline-block;padding:.08rem .6rem;border-radius:999px;font-size:.77rem;"
    "font-weight:700;white-space:nowrap}\n"
    ".sev-critical{background:var(--crit-bg);color:var(--crit)}"
    ".sev-high{background:var(--high-bg);color:var(--high)}"
    ".sev-medium{background:var(--med-bg);color:var(--med)}"
    ".sev-low{background:var(--low-bg);color:var(--low)}"
    ".sev-info{background:var(--info-bg);color:var(--info)}"
    ".sev-other{background:var(--other-bg);color:var(--other)}\n"
    ".state{display:inline-flex;align-items:center;gap:.5rem;font-size:.87rem;font-weight:650;"
    "white-space:nowrap}\n"
    ".track{display:inline-flex;gap:2px}\n"
    ".track i{width:12px;height:5px;border-radius:2px;background:var(--line)}\n"
    ".track i.on{background:var(--accent)}\n"
    ".state-fixed .track i.on{background:var(--ok-line)}\n"
    ".state-rejected{color:var(--muted)}\n"
    ".hubs{display:grid;grid-template-columns:minmax(0,1fr);gap:.75rem}\n"
    ".hub{padding:.85rem .95rem;border-radius:12px;background:var(--sunk);"
    "border:1px solid var(--line)}\n"
    ".hub-top{display:flex;align-items:center;gap:.55rem;min-width:0}\n"
    ".hub-name{min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;"
    "font-weight:650}\n"
    ".hub-top .ver{margin-left:auto}\n"
    ".hub-top+.small{margin:.1rem 0 0 1.2rem}\n"
    ".dot{flex:none;display:inline-block;width:.6rem;height:.6rem;border-radius:50%;"
    "background:var(--off)}\n"
    ".hub-on .dot,.dot-on{background:var(--ok-line);"
    "box-shadow:0 0 0 3px color-mix(in srgb,var(--ok-line) 22%,transparent)}\n"
    ".hub-idle .dot{background:var(--idle)}\n"
    ".tile-note .dot{margin:0 .5rem 0 .2rem;width:.5rem;height:.5rem}\n"
    ".hub-off{background:transparent;border-style:dashed}\n"
    ".ver{flex:none;padding:.05rem .5rem;border-radius:6px;background:var(--other-bg);"
    "color:var(--other);font-size:.78rem;font-weight:650;font-variant-numeric:tabular-nums;"
    "white-space:nowrap}\n"
    ".ver-old{background:var(--med-bg);color:var(--med)}\n"
    ".counts{display:grid;grid-template-columns:repeat(3,1fr);gap:.55rem .75rem;"
    "margin-top:.75rem;padding-top:.7rem;border-top:1px solid var(--line)}\n"
    ".counts div{display:flex;flex-direction:column-reverse}\n"
    ".counts dt{color:var(--muted);font-size:.76rem}\n"
    ".counts dd{margin:0;font-weight:680;font-size:1.05rem;line-height:1.2;"
    "font-variant-numeric:tabular-nums}\n"
    ".nostatus{margin:.55rem 0 0 1.2rem}\n"
    ".hub-wide{padding:1rem 1.1rem}.hub-wide p{margin:.5rem 0 .25rem}\n"
    ".uptodate{color:var(--muted);font-size:.9rem}\n"
    ".links li{padding:.3rem 0;overflow-wrap:anywhere}.links .state,.links .ver{margin-left:.4rem}\n"
    ".empty{display:grid;justify-items:center;text-align:center;gap:.25rem;padding:3rem 1rem;"
    "color:var(--muted)}\n"
    ".empty strong{color:var(--text);font-size:1.05rem}.empty p{margin:0;max-width:26rem}\n"
    ".empty .logo{width:4rem;height:4rem;opacity:.55;margin-bottom:.5rem}\n"
    ".crumb{margin:0 0 .9rem;font-weight:600}.crumb a{text-decoration:none}\n"
    ".hero{padding:1.5rem 1.6rem}\n"
    ".hero .p-meta{margin:0}\n"
    ".hero-title{margin:.7rem 0 1.5rem;font-size:1.5rem;line-height:1.3;letter-spacing:-.02em;"
    "text-wrap:balance;overflow-wrap:anywhere}\n"
    ".stepper{display:grid;grid-template-columns:repeat(4,1fr);font-size:.87rem;"
    "font-weight:600;color:var(--muted)}\n"
    ".stepper li{position:relative;padding-top:1.35rem}\n"
    ".stepper li::before{content:'';position:absolute;top:.4rem;left:0;right:0;height:3px;"
    "background:var(--line)}\n"
    ".stepper li:last-child::before{right:auto;width:0}\n"
    ".stepper li b{position:absolute;top:0;left:0;width:1rem;height:1rem;border-radius:50%;"
    "background:var(--panel);border:3px solid var(--line)}\n"
    ".stepper .done::before{background:var(--accent)}"
    ".stepper .done b{background:var(--accent);border-color:var(--accent)}\n"
    ".stepper .now{color:var(--text)}"
    ".stepper .now b{border-color:var(--accent);box-shadow:0 0 0 4px var(--accent-soft)}\n"
    ".table-wrap{overflow-x:auto}\n"
    "table{width:100%;border-collapse:collapse}\n"
    "th,td{text-align:left;vertical-align:middle;padding:.6rem .75rem .6rem 0;"
    "border-top:1px solid var(--line)}\n"
    "thead th{border-top:0;padding-top:0;font-size:.8rem;font-weight:600;color:var(--muted);"
    "white-space:nowrap}\n"
    ".num{text-align:right;font-variant-numeric:tabular-nums;white-space:nowrap}\n"
    "th.num,td.num{padding-left:.75rem}\n"
    "td.num+td,th.num+th{padding-left:1.25rem}td>strong{white-space:nowrap}\n"
    ".bars .grow{width:55%;min-width:8rem}.bars tbody th{width:1%}\n"
    ".bars .meter{height:12px;border-radius:0 4px 4px 0;background:transparent}\n"
    ".kv{display:inline-block;margin:0 .4rem .2rem 0;padding:.05rem .5rem;border-radius:6px;"
    "background:var(--other-bg);color:var(--other);font-size:.82rem}\n"
    ".kv b{font-weight:600;margin-right:.4rem;opacity:.75}\n"
    ".checks{display:flex;flex-wrap:wrap;gap:.5rem}\n"
    ".checks li{display:inline-flex;align-items:center;gap:.5rem;padding:.35rem .75rem;"
    "border-radius:10px;border:1px solid var(--line);background:var(--sunk)}\n"
    ".checks b{font-weight:700}.checks .ok b{color:var(--ok)}.checks .bad b{color:var(--crit)}"
    ".checks .na b{color:var(--muted)}\n"
    ".quote{margin:0 0 .75rem;padding:.9rem 1.1rem;border-radius:12px;background:var(--sunk);"
    "border:1px solid var(--line)}\n"
    ".quote blockquote{margin:0;white-space:pre-wrap;overflow-wrap:anywhere}\n"
    ".quote figcaption{margin-top:.55rem;color:var(--muted);font-size:.85rem}\n"
    "footer{padding:.25rem 0 1.5rem}\n"
    "body.center{display:grid;place-items:center;padding:1rem;"
    "background:radial-gradient(48rem 30rem at 50% -8rem,var(--glow),transparent 72%) "
    "no-repeat,var(--bg)}\n"
    ".login{position:relative;width:100%;max-width:26rem;padding:0}\n"
    ".login-art{position:absolute;inset:-9rem -10rem auto auto;opacity:.1;pointer-events:none}\n"
    ".login-art .logo{width:26rem;height:26rem}\n"
    ".login .card{position:relative;padding:2.1rem 2rem 1.6rem}\n"
    ".login .brand{font-size:1.3rem;margin-bottom:.35rem}.login .logo{width:2.4rem;height:2.4rem}"
    ".login .login-art .logo{width:26rem;height:26rem}\n"
    ".login p{margin:.25rem 0 0}.login .small{margin-top:1.1rem}\n"
    ".login-form label{display:block;font-weight:600;margin:1.1rem 0 .35rem}\n"
    ".login-form input{display:block;width:100%;font:inherit;padding:.62rem .75rem;"
    "border-radius:9px;border:1px solid var(--field);background:var(--sunk);"
    "color:var(--text)}\n"
    ".login .alert{margin:1rem 0 0;padding:.6rem .8rem;border-radius:9px;"
    "background:var(--crit-bg);color:var(--crit);font-weight:600}\n"
    "@media (max-width:1040px){.cols{grid-template-columns:minmax(0,1fr)}"
    ".cols .hubs{grid-template-columns:repeat(auto-fit,minmax(min(100%,17rem),1fr))}}\n"
    "@media (max-width:720px){main{padding:1rem}.top-in{padding:.6rem 1rem 0;gap:0 1rem}"
    ".who-name{display:none}.tabs{order:3;width:100%;margin-top:.3rem}"
    ".tabs a{padding:.45rem .1rem}.tiles{grid-template-columns:1fr 1fr;gap:.65rem}"
    ".tile{padding:.85rem .95rem}.tile-value{font-size:1.35rem}.panel{padding:1rem}"
    ".problem{grid-template-columns:1fr 1fr;gap:.6rem 1rem;align-items:start}"
    ".p-main{grid-column:1/-1}.hero-title{font-size:1.22rem}.login-art{display:none}}\n"
    ".login .notice{margin:1rem 0 0;padding:.75rem .9rem;border-radius:9px;"
    "background:var(--sunk);border:1px solid var(--line)}\n"
    ".login .notice p{margin:0 0 .5rem}\n"
    ".login .notice pre{margin:0;padding:.5rem .6rem;border-radius:6px;background:var(--panel);"
    "border:1px solid var(--line);white-space:pre-wrap;overflow-wrap:anywhere}"
)


def _sql_in_list(values: Sequence[str]) -> str:
    return ", ".join(f"'{value}'" for value in values)


# Schema history. Each step is (version, single SQL statements) and must be idempotent
# (IF NOT EXISTS and the like); steps run in order inside the one BEGIN IMMEDIATE that
# opens the store, which cannot hold executescript, so every statement stands alone.
# Version 1 is the schema from before PRAGMA user_version was used. To change the
# schema, append (2, (...)); never edit a released step.
MIGRATIONS: tuple[tuple[int, tuple[str, ...]], ...] = (
    (
        1,
        (
            """CREATE TABLE IF NOT EXISTS hubs (
    hub_id TEXT PRIMARY KEY,
    label TEXT NOT NULL,
    version TEXT NOT NULL,
    last_seen TEXT NOT NULL
)""",
            f"""CREATE TABLE IF NOT EXISTS problems (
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
)""",
            "CREATE INDEX IF NOT EXISTS problems_status ON problems(status)",
            """CREATE TABLE IF NOT EXISTS reports (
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
)""",
            "CREATE INDEX IF NOT EXISTS reports_problem ON reports(problem_id)",
            f"""CREATE TABLE IF NOT EXISTS confirmations (
    problem_id INTEGER NOT NULL REFERENCES problems(id),
    hub_id TEXT NOT NULL,
    version TEXT NOT NULL,
    verdict TEXT NOT NULL CHECK (verdict IN ({_sql_in_list(VERDICTS)})),
    created_at TEXT NOT NULL,
    UNIQUE (problem_id, hub_id, version)
)""",
        ),
    ),
    (
        2,
        (
            # The counts a hub's hello carried: one row per hub, replaced by the next hello
            # that has a status. A table, not columns on hubs, because ADD COLUMN is not
            # idempotent.
            """CREATE TABLE IF NOT EXISTS hub_status (
    hub_id TEXT PRIMARY KEY,
    status_json TEXT NOT NULL,
    received_at TEXT NOT NULL
)""",
        ),
    ),
)
LEGACY_SCHEMA_VERSION = 1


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


# The counts a hub's hello may carry in its optional ``status`` object. Integers only, so
# nothing private can leave the hub; every key is optional.
HUB_STATUS_KEYS = (
    "workers_running",
    "cards_pending",
    "cards_processing",
    "cards_review",
    "needfix_open",
    "roadmap_open",
)
HUB_STATUS_LABELS = {
    "workers_running": "Workers",
    "cards_pending": "Pending",
    "cards_processing": "Running",
    "cards_review": "Review",
    "needfix_open": "NeedFix",
    "roadmap_open": "Roadmap",
}


def _hub_status(value: Any) -> dict[str, int]:
    body = _require_fields(value, HUB_STATUS_KEYS, (), "status")
    return {
        key: int(_measure(body[key], f"status.{key}", integer=True))
        for key in HUB_STATUS_KEYS
        if key in body
    }


def _stored_status(raw: Any) -> dict[str, int] | None:
    """The status object of a stored row; None when there is none or it is unreadable."""
    if raw is None:
        return None
    try:
        stored = json.loads(raw)
    except (TypeError, ValueError):
        return None
    if not isinstance(stored, dict):
        return None
    return {
        key: stored[key]
        for key in HUB_STATUS_KEYS
        if isinstance(stored.get(key), int) and not isinstance(stored.get(key), bool)
    }


def validate_hello(payload: Any) -> dict[str, Any]:
    fields = ("hub_id", "label", "version", "status")
    body = _require_fields(payload, fields, fields[:3], "hello")
    hello: dict[str, Any] = {
        "hub_id": _hub_id(body["hub_id"]),
        "label": _text(body["label"], "label", MAX_LABEL_CHARS),
        "version": _version(body["version"], "version"),
    }
    if "status" in body:
        status = _hub_status(body["status"])
        if status:
            hello["status"] = status
    return hello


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


def _version_tuple(value: str) -> tuple[int, int, int] | None:
    """(major, minor, patch) of an X.Y.Z version; None for anything else (never guessed)."""
    if SEMVER_RE.fullmatch(value) is None:
        return None
    major, minor, patch = (int(part) for part in value.split("."))
    return major, minor, patch


# One problem with its summed measured cost; list_problems and problem_detail share it.
_PROBLEM_SELECT = (
    "SELECT p.id, p.signature, p.title, p.tool, p.kind, p.severity, p.status, "
    "p.fixed_in_version, p.created_at, p.updated_at, "
    "COUNT(r.id) AS n_evidence, COUNT(DISTINCT r.hub_id) AS n_hubs, "
    "COALESCE(SUM(r.unmeasured = 0), 0) AS n_measured, "
    "COALESCE(SUM(r.unmeasured = 1), 0) AS n_unmeasured, "
    "TOTAL(r.lost_seconds) AS sum_lost_seconds, "
    "TOTAL(r.lost_tokens) AS sum_lost_tokens "
    "FROM problems p LEFT JOIN reports r ON r.problem_id = p.id"
)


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
            self.schema_version = self._migrate(conn, MIGRATIONS)

    def _migrate(
        self, conn: sqlite3.Connection, migrations: Sequence[tuple[int, Sequence[str]]]
    ) -> int:
        """Run every step newer than PRAGMA user_version in one BEGIN IMMEDIATE.

        The version is read inside the transaction, so two processes opening the same
        file take turns and the second one finds nothing left to do. A database that has
        tables but user_version 0 predates versioning and counts as version 1. A database
        newer than this code is refused. Returns the version the database is now at.
        """
        versions = [version for version, _statements in migrations]
        if versions != list(range(1, len(versions) + 1)):
            raise RuntimeError(f"migration versions must be 1..N in order; got {versions}")
        latest = versions[-1]
        conn.execute("BEGIN IMMEDIATE")
        try:
            current = int(conn.execute("PRAGMA user_version").fetchone()[0])
            if current == 0 and conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'problems'"
            ).fetchone():
                current = LEGACY_SCHEMA_VERSION
            if current > latest:
                raise RuntimeError(
                    f"{self.db_path} has schema version {current}; this server only "
                    f"understands up to {latest}; run a newer server"
                )
            for version, statements in migrations:
                if version > current:
                    for statement in statements:
                        conn.execute(statement)
            # PRAGMA takes no bound parameters; latest is an int from the list above.
            conn.execute(f"PRAGMA user_version = {latest}")
        except BaseException:
            conn.execute("ROLLBACK")
            raise
        conn.execute("COMMIT")
        return latest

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

    def hello(self, hub: Mapping[str, Any], now: str) -> dict[str, Any]:
        status = hub.get("status")
        with self._write() as conn:
            conn.execute(
                "INSERT INTO hubs(hub_id, label, version, last_seen) VALUES (?, ?, ?, ?) "
                "ON CONFLICT(hub_id) DO UPDATE SET label = excluded.label, "
                "version = excluded.version, last_seen = excluded.last_seen",
                (hub["hub_id"], hub["label"], hub["version"], now),
            )
            if status:
                # A hello without a status leaves the stored row and its own time alone.
                conn.execute(
                    "INSERT INTO hub_status(hub_id, status_json, received_at) VALUES (?, ?, ?) "
                    "ON CONFLICT(hub_id) DO UPDATE SET status_json = excluded.status_json, "
                    "received_at = excluded.received_at",
                    (hub["hub_id"], json.dumps(status, sort_keys=True), now),
                )
        return {**hub, "last_seen": now}

    @staticmethod
    def _drop_old_closed(conn: sqlite3.Connection, now: str) -> None:
        """Delete the closed problems nobody reported for CLOSED_RETENTION_DAYS, rows included."""
        today = _parse_utc(now)
        if today is None:
            return
        cutoff = (today - timedelta(days=CLOSED_RETENTION_DAYS)).strftime("%Y-%m-%dT%H:%M:%SZ")
        old = (
            f"SELECT id FROM problems WHERE status NOT IN ({_sql_in_list(OPEN_STATUSES)}) "
            "AND updated_at < ?"
        )
        conn.execute(f"DELETE FROM reports WHERE problem_id IN ({old})", (cutoff,))
        conn.execute(f"DELETE FROM confirmations WHERE problem_id IN ({old})", (cutoff,))
        conn.execute(f"DELETE FROM problems WHERE id IN ({old})", (cutoff,))

    def add_report(self, report: Mapping[str, Any], now: str) -> dict[str, Any]:
        measured = report["measured"]
        with self._write() as conn:
            # Only a report makes the store grow, so a report is when it is tidied; before
            # the insert, so an old closed problem that comes back is a new one.
            self._drop_old_closed(conn, now)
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
            stored = conn.execute(
                "SELECT id, status FROM problems WHERE signature = ?", (report["signature"],)
            ).fetchone()
            problem_id = int(stored["id"])
            if merged:
                conn.execute("UPDATE problems SET updated_at = ? WHERE id = ?", (now, problem_id))
            if stored["status"] == DECLINED_STATUS:
                # Still seen, still declined: the time moves, the evidence does not pile up.
                return {"problem_id": problem_id, "merged": merged}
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
            if conn.execute("SELECT 1 FROM problems WHERE id = ?", (problem_id,)).fetchone() is None:
                raise _not_found(f"problem {problem_id} does not exist")
            if change["status"] == FIXED_STATUS:
                refusal = self._fix_refusal(conn, problem_id, change["fixed_in_version"])
                if refusal is not None:
                    raise RequestError(HTTPStatus.CONFLICT, "fix_not_evidenced", refusal)
            conn.execute(
                "UPDATE problems SET status = ?, fixed_in_version = ?, updated_at = ? "
                "WHERE id = ?",
                (change["status"], change["fixed_in_version"], now, problem_id),
            )
        return {"problem_id": problem_id, **change}

    @staticmethod
    def _fix_refusal(
        conn: sqlite3.Connection, problem_id: int, fixed_in_version: str | None
    ) -> str | None:
        """Why 'fixed' is refused, or None when the confirmations prove the fix.

        Proof is a confirmed_fixed at or after fixed_in_version and no still_present at
        or after it. A version that is not X.Y.Z never counts as a confirmation and
        always counts as a contradiction, because it cannot be shown to be older.
        """
        if fixed_in_version is None:
            return (
                "status fixed needs fixed_in_version (X.Y.Z) and a confirmed_fixed "
                "confirmation at or after it"
            )
        needed = _version_tuple(fixed_in_version)
        if needed is None:
            return (
                f"fixed_in_version {fixed_in_version!r} is not X.Y.Z, so confirmations "
                "cannot be compared with it"
            )
        confirmed = False
        for row in conn.execute(
            "SELECT hub_id, version, verdict FROM confirmations "
            "WHERE problem_id = ? AND verdict IN (?, ?) ORDER BY hub_id, version",
            (problem_id, VERDICT_CONFIRMED_FIXED, VERDICT_STILL_PRESENT),
        ):
            seen = _version_tuple(row["version"])
            if row["verdict"] == VERDICT_STILL_PRESENT:
                if seen is None or seen >= needed:
                    return (
                        f"hub {row['hub_id']} reports still_present at {row['version']}, "
                        f"at or after fixed_in_version {fixed_in_version}"
                    )
            elif seen is not None and seen >= needed:
                confirmed = True
        if not confirmed:
            return f"no confirmed_fixed confirmation at or after fixed_in_version {fixed_in_version}"
        return None

    @staticmethod
    def _reopen_if_contradicted(
        conn: sqlite3.Connection, problem_id: int, version: str, now: str
    ) -> None:
        """A still_present at or after fixed_in_version reopens a fixed problem as new."""
        row = conn.execute(
            "SELECT status, fixed_in_version FROM problems WHERE id = ?", (problem_id,)
        ).fetchone()
        if row["status"] != FIXED_STATUS:
            return
        needed = None if row["fixed_in_version"] is None else _version_tuple(row["fixed_in_version"])
        seen = _version_tuple(version)
        if needed is None or seen is None or seen >= needed:
            conn.execute(
                "UPDATE problems SET status = ?, fixed_in_version = NULL, updated_at = ? "
                "WHERE id = ?",
                (REOPENED_STATUS, now, problem_id),
            )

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
            if confirmation["verdict"] == VERDICT_STILL_PRESENT:
                self._reopen_if_contradicted(conn, problem_id, confirmation["version"], now)
            conn.execute("UPDATE problems SET updated_at = ? WHERE id = ?", (now, problem_id))
        return {"problem_id": problem_id, **confirmation}

    @staticmethod
    def _problem_dict(row: sqlite3.Row) -> dict[str, Any]:
        return {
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
            "lost_seconds": None if not row["n_measured"] else float(row["sum_lost_seconds"]),
            "lost_tokens": (
                None if not row["n_measured"] else int(round(row["sum_lost_tokens"]))
            ),
            "confirmations": {verdict: 0 for verdict in VERDICTS},
            "confirmation_details": [],
            "confirmation_details_truncated": False,
        }

    @staticmethod
    def _attach_confirmations(
        conn: sqlite3.Connection, problems: Mapping[int, dict[str, Any]]
    ) -> None:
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

    def list_hubs(self) -> dict[str, Any]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT h.hub_id, h.label, h.version, h.last_seen, "
                "s.status_json, s.received_at AS status_at FROM hubs h "
                "LEFT JOIN hub_status s ON s.hub_id = h.hub_id "
                "ORDER BY h.last_seen DESC, h.hub_id LIMIT ?",
                (MAX_LISTED_HUBS + 1,),
            ).fetchall()
        hubs = []
        for row in rows[:MAX_LISTED_HUBS]:
            hub = {key: row[key] for key in ("hub_id", "label", "version", "last_seen")}
            hub["status"] = _stored_status(row["status_json"])
            hub["status_at"] = row["status_at"] if hub["status"] is not None else None
            hubs.append(hub)
        return {"hubs": hubs, "truncated": len(rows) > MAX_LISTED_HUBS}

    def list_problems(
        self,
        status: str | Sequence[str] | None,
        *,
        limit: int = DEFAULT_PAGE_LIMIT,
        offset: int = 0,
    ) -> dict[str, Any]:
        """One ranked page of the problems with ``status`` (one or several; None is all)."""
        if not 1 <= limit <= MAX_PAGE_LIMIT:
            raise ValueError(f"limit must be 1..{MAX_PAGE_LIMIT}; got {limit}")
        if not 0 <= offset <= MAX_PAGE_OFFSET:
            raise ValueError(f"offset must be 0..{MAX_PAGE_OFFSET}; got {offset}")
        params = (status,) if isinstance(status, str) else tuple(status or ())
        where = f"WHERE p.status IN ({', '.join('?' * len(params))})" if params else ""
        # Ranking: problems with any measured report first, then summed measured
        # lost_seconds, summed measured lost_tokens, evidence count, oldest id.
        # TOTAL skips the NULL cost columns of unmeasured reports; opinion is never read.
        # TOTAL, not SUM: it returns a float and never raises "integer overflow" once the
        # summed lost_tokens pass 2**63-1. It yields 0.0 for no rows, so "unmeasured" is
        # keyed on n_measured == 0 below, never on a NULL sum.
        with self._connect() as conn:
            rows = conn.execute(
                f"{_PROBLEM_SELECT} {where} GROUP BY p.id ORDER BY n_measured = 0, "
                "sum_lost_seconds DESC, sum_lost_tokens DESC, n_evidence DESC, p.id "
                "LIMIT ? OFFSET ?",
                (*params, limit + 1, offset),
            ).fetchall()
            # One extra row says whether another page follows. Confirmations are read
            # only for the ids of the returned page.
            problems = {int(row["id"]): self._problem_dict(row) for row in rows[:limit]}
            self._attach_confirmations(conn, problems)
        has_more = len(rows) > limit
        return {
            "problems": list(problems.values()),
            "limit": limit,
            "offset": offset,
            "next_offset": offset + len(problems) if has_more else None,
            "truncated": has_more,
        }

    def problem_detail(self, problem_id: int) -> dict[str, Any]:
        """One problem with its evidence cases, the opinions and the related problems."""
        with self._connect() as conn:
            row = conn.execute(
                f"{_PROBLEM_SELECT} WHERE p.id = ? GROUP BY p.id", (problem_id,)
            ).fetchone()
            if row is None:
                raise _not_found(f"problem {problem_id} does not exist")
            problems = {problem_id: self._problem_dict(row)}
            self._attach_confirmations(conn, problems)
            case_rows = conn.execute(
                "SELECT hub_id, version, conditions_json, measured_json, unmeasured, "
                "lost_seconds, lost_tokens, related_signatures_json, opinion, created_at "
                "FROM reports WHERE problem_id = ? ORDER BY id LIMIT ?",
                (problem_id, MAX_EVIDENCE_CASES + 1),
            ).fetchall()
            cases: list[dict[str, Any]] = []
            related_signatures: dict[str, None] = {}
            for case in case_rows[:MAX_EVIDENCE_CASES]:
                measured = None if case["measured_json"] is None else json.loads(case["measured_json"])
                cases.append(
                    {
                        "hub_id": case["hub_id"],
                        "version": case["version"],
                        "conditions": json.loads(case["conditions_json"]),
                        "occurrences": None if measured is None else measured["occurrences"],
                        "cost": (
                            None
                            if measured is None
                            else {
                                "lost_seconds": float(case["lost_seconds"]),
                                "lost_tokens": int(case["lost_tokens"]),
                            }
                        ),
                        # The reporting model's suggestion: never evidence, never ranked.
                        "opinion": case["opinion"],
                        "created_at": case["created_at"],
                    }
                )
                related_signatures.update(dict.fromkeys(json.loads(case["related_signatures_json"])))
            related = self._related_problems(conn, problem_id, list(related_signatures))
            history, history_truncated = self._version_history(conn, problem_id)
        return {
            "problem": problems[problem_id],
            "evidence_cases": cases,
            "evidence_truncated": len(case_rows) > MAX_EVIDENCE_CASES,
            "version_history": history,
            "version_history_truncated": history_truncated,
            "opinion_note": "opinion is the reporting model's suggestion, not evidence",
            "related_problems": related[:MAX_RELATED_PROBLEMS],
            "related_truncated": len(related) > MAX_RELATED_PROBLEMS,
        }

    @staticmethod
    def _version_history(
        conn: sqlite3.Connection, problem_id: int
    ) -> tuple[list[dict[str, Any]], bool]:
        """One row per reporting version over ALL reports of the problem, oldest first.

        X.Y.Z versions come first, numerically; any other string follows alphabetically.
        Past MAX_VERSION_HISTORY_ROWS the newest rows are kept (the tail) and the flag is set.
        """
        # TOTAL, not SUM, for the same reason as in list_problems: it never raises on
        # integer overflow. It yields 0.0 for no measured value, so "unmeasured" is keyed on
        # n_measured == 0 below, never on a NULL sum.
        rows = conn.execute(
            "SELECT version, COUNT(*) AS n_reports, "
            "COALESCE(SUM(unmeasured = 0), 0) AS n_measured, "
            "COALESCE(SUM(unmeasured = 1), 0) AS n_unmeasured, "
            "TOTAL(json_extract(measured_json, '$.occurrences')) AS sum_occurrences, "
            "TOTAL(lost_seconds) AS sum_lost_seconds, TOTAL(lost_tokens) AS sum_lost_tokens "
            "FROM reports WHERE problem_id = ? GROUP BY version",
            (problem_id,),
        ).fetchall()
        history: list[dict[str, Any]] = []
        for row in rows:
            measured = int(row["n_measured"]) > 0
            occurrences = int(round(row["sum_occurrences"])) if measured else None
            history.append(
                {
                    "version": row["version"],
                    "reports": int(row["n_reports"]),
                    "measured_reports": int(row["n_measured"]),
                    "unmeasured_reports": int(row["n_unmeasured"]),
                    # No measured report: None, never TOTAL's 0 (see _problem_dict).
                    "occurrences": occurrences,
                    "lost_seconds": float(row["sum_lost_seconds"]) if measured else None,
                    "lost_tokens": int(round(row["sum_lost_tokens"])) if measured else None,
                    "sample": (
                        "sufficient"
                        if occurrences is not None and occurrences >= MIN_VERSION_OCCURRENCES
                        else "insufficient"
                    ),
                }
            )

        def order(item: Mapping[str, Any]) -> tuple[int, tuple[int, int, int], str]:
            parsed = _version_tuple(item["version"])
            return (0, parsed, "") if parsed is not None else (1, (0, 0, 0), item["version"])

        history.sort(key=order)
        truncated = len(history) > MAX_VERSION_HISTORY_ROWS
        # The newest X.Y.Z rows take the limit first; other strings only fill what is left.
        numbered = [item for item in history if order(item)[0] == 0][-MAX_VERSION_HISTORY_ROWS:]
        others = [item for item in history if order(item)[0] == 1]
        others = others[: MAX_VERSION_HISTORY_ROWS - len(numbered)]
        return numbered + others, truncated

    @staticmethod
    def _related_problems(
        conn: sqlite3.Connection, problem_id: int, signatures: Sequence[str]
    ) -> list[dict[str, Any]]:
        """Known problems behind the related signatures; an unknown signature is skipped."""
        found: list[dict[str, Any]] = []
        for start in range(0, len(signatures), CONFIRMATION_QUERY_CHUNK):
            chunk = signatures[start : start + CONFIRMATION_QUERY_CHUNK]
            marks = ", ".join("?" for _ in chunk)
            for row in conn.execute(
                "SELECT id, signature, title, status FROM problems "
                f"WHERE signature IN ({marks}) AND id != ?",
                (*chunk, problem_id),
            ):
                found.append(
                    {
                        "id": int(row["id"]),
                        "signature": row["signature"],
                        "title": row["title"],
                        "status": row["status"],
                    }
                )
        return sorted(found, key=lambda item: item["id"])

    def versions_view(self) -> dict[str, Any]:
        """Per hub, the problems it reported that are fixed in a newer X.Y.Z than it runs."""
        with self._connect() as conn:
            hubs = conn.execute(
                "SELECT hub_id, label, version FROM hubs ORDER BY hub_id LIMIT ?",
                (MAX_LISTED_HUBS + 1,),
            ).fetchall()
            fixed = conn.execute(
                "SELECT DISTINCT r.hub_id, p.id, p.title, p.fixed_in_version FROM reports r "
                "JOIN problems p ON p.id = r.problem_id "
                "WHERE p.status = ? AND p.fixed_in_version IS NOT NULL ORDER BY p.id, r.hub_id "
                "LIMIT ?",
                (FIXED_STATUS, MAX_VERSION_ROWS + 1),
            ).fetchall()
        by_hub: dict[str, list[sqlite3.Row]] = {}
        for row in fixed[:MAX_VERSION_ROWS]:
            by_hub.setdefault(row["hub_id"], []).append(row)
        entries = []
        for hub in hubs[:MAX_LISTED_HUBS]:
            running = _version_tuple(hub["version"])
            problems = []
            for row in by_hub.get(hub["hub_id"], ()) if running is not None else ():
                fixed_in = _version_tuple(row["fixed_in_version"])
                if fixed_in is not None and fixed_in > running:
                    problems.append(
                        {
                            "id": int(row["id"]),
                            "title": row["title"],
                            "fixed_in_version": row["fixed_in_version"],
                        }
                    )
            entries.append(
                {
                    "hub_id": hub["hub_id"],
                    "label": hub["label"],
                    "version": hub["version"],
                    "comparable": running is not None,
                    "problems": problems,
                }
            )
        return {
            "hubs": entries,
            "truncated": len(hubs) > MAX_LISTED_HUBS or len(fixed) > MAX_VERSION_ROWS,
        }

    def summary(self) -> dict[str, Any]:
        """Exact totals for the page tiles, independent of the listing caps and filters.

        The cost is that of the open problems only, so the tiles add up to what is listed.
        """
        with self._connect() as conn:
            hub_count = int(conn.execute("SELECT COUNT(*) FROM hubs").fetchone()[0])
            by_status = {status: 0 for status in PROBLEM_STATUSES}
            for row in conn.execute("SELECT status, COUNT(*) AS n FROM problems GROUP BY status"):
                by_status[row["status"]] = int(row["n"])
            cost = conn.execute(
                "SELECT COALESCE(SUM(unmeasured = 0), 0) AS n_measured, "
                "TOTAL(lost_seconds) AS lost_seconds, TOTAL(lost_tokens) AS lost_tokens "
                "FROM reports WHERE problem_id IN "
                f"(SELECT id FROM problems WHERE status IN ({_sql_in_list(OPEN_STATUSES)}))"
            ).fetchone()
        measured = int(cost["n_measured"])
        return {
            "hubs": hub_count,
            "problems_by_status": by_status,
            "open_problems": sum(by_status[status] for status in OPEN_STATUSES),
            "measured_reports": measured,
            # Same rule as list_problems: no measured report means None, never 0.
            "lost_seconds": float(cost["lost_seconds"]) if measured else None,
            "lost_tokens": int(round(cost["lost_tokens"])) if measured else None,
        }


# --------------------------------------------------------------------------- accounts


class AccountError(ValueError):
    """A username or new password that does not satisfy the account rules."""


class UsersFileError(Exception):
    """users.json exists but cannot be read, parsed or written; every login fails closed."""


def validate_username(value: Any) -> str:
    if not isinstance(value, str) or USERNAME_RE.fullmatch(value) is None:
        raise AccountError(f"the username must be {USERNAME_RULE}")
    return value


def validate_new_password(value: Any) -> str:
    if not isinstance(value, str):
        raise AccountError("the password must be text")
    if not MIN_PASSWORD_CHARS <= len(value) <= MAX_PASSWORD_CHARS:
        raise AccountError(
            f"the password must be {MIN_PASSWORD_CHARS}..{MAX_PASSWORD_CHARS} characters; "
            f"got {len(value)}"
        )
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        raise AccountError("the password is not valid Unicode text") from None
    return value


def _pbkdf2(password: str, salt: bytes, iterations: int) -> bytes:
    return hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, iterations)


def hash_password(password: str) -> dict[str, Any]:
    """One users.json record: random salt, iteration count and PBKDF2-HMAC-SHA256 hash."""
    salt = secrets.token_bytes(PBKDF2_SALT_BYTES)
    return {
        "salt": salt.hex(),
        "iterations": PBKDF2_ITERATIONS,
        "hash": _pbkdf2(password, salt, PBKDF2_ITERATIONS).hex(),
    }


def _record_parts(record: Any) -> tuple[bytes, int, bytes] | None:
    """(salt, iterations, hash) of a well-formed record; None for anything else."""
    if not isinstance(record, dict) or set(record) != {"salt", "iterations", "hash"}:
        return None
    salt, iterations, digest = record["salt"], record["iterations"], record["hash"]
    if isinstance(iterations, bool) or not isinstance(iterations, int):
        return None
    # Below the minimum is a weak record and is refused; the maximum bounds the work.
    if not PBKDF2_ITERATIONS <= iterations <= MAX_PBKDF2_ITERATIONS:
        return None
    if not isinstance(salt, str) or SALT_HEX_RE.fullmatch(salt) is None:
        return None
    if not isinstance(digest, str) or HASH_HEX_RE.fullmatch(digest) is None:
        return None
    return bytes.fromhex(salt), iterations, bytes.fromhex(digest)


# Compared against when the user is unknown or the record unusable, so a failed login
# costs one PBKDF2 run either way and timing does not reveal which names exist.
_DUMMY_SALT = secrets.token_bytes(PBKDF2_SALT_BYTES)
_DUMMY_HASH = secrets.token_bytes(32)


def verify_login(users: Mapping[str, Any], username: str, password: str) -> bool:
    parts = _record_parts(users.get(username)) if USERNAME_RE.fullmatch(username) else None
    salt, iterations, expected = parts or (_DUMMY_SALT, PBKDF2_ITERATIONS, _DUMMY_HASH)
    candidate = _pbkdf2(password, salt, iterations)
    return hmac.compare_digest(candidate, expected) and parts is not None


def users_path(data_dir: Path) -> Path:
    return Path(data_dir) / USERS_FILENAME


def load_users(path: Path) -> dict[str, Any] | None:
    """Read users.json: None when it does not exist, UsersFileError when it is unusable."""
    try:
        with Path(path).open("rb") as handle:
            raw = handle.read(MAX_USERS_FILE_BYTES + 1)
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise UsersFileError(f"cannot read {path}: {exc.strerror or exc}") from None
    if len(raw) > MAX_USERS_FILE_BYTES:
        raise UsersFileError(f"{path} exceeds {MAX_USERS_FILE_BYTES} bytes")
    try:
        users = json.loads(raw.decode("utf-8"))
    except (ValueError, RecursionError) as exc:
        raise UsersFileError(f"{path} is not valid UTF-8 JSON: {exc}") from None
    if not isinstance(users, dict):
        raise UsersFileError(f"{path} must hold one JSON object of username to record")
    return users


def _write_users(path: Path, users: Mapping[str, Any]) -> None:
    """Write atomically: a temp file in the same directory, then os.replace."""
    body = (json.dumps(users, indent=2, sort_keys=True) + "\n").encode("utf-8")
    tmp = path.with_name(f".{path.name}.{secrets.token_hex(8)}.tmp")
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0)
        with os.fdopen(os.open(tmp, flags, 0o600), "wb") as handle:
            handle.write(body)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
    except OSError as exc:
        raise UsersFileError(f"cannot write {path}: {exc.strerror or exc}") from None
    finally:
        with contextlib.suppress(OSError):
            tmp.unlink(missing_ok=True)


def set_password(data_dir: Path, username: str, password: str) -> Path:
    """Create or replace one account; every other account stays as it is."""
    username = validate_username(username)
    password = validate_new_password(password)
    path = users_path(data_dir)
    # An unreadable users.json is refused, never silently replaced by a one-user file.
    users = load_users(path) or {}
    users[username] = hash_password(password)
    _write_users(path, users)
    return path


def _form_value(form: Mapping[str, list[str]], name: str) -> str:
    values = form.get(name) or []
    return values[0] if len(values) == 1 else ""


class SessionStore:
    """Login sessions in memory, keyed by sha256 of the cookie value, with an expiry.

    A restart logs everyone out by design. The store is bounded: expired sessions are
    pruned on every create and, at capacity, the oldest session is evicted.
    """

    def __init__(
        self,
        *,
        max_age_seconds: float = SESSION_MAX_AGE_SECONDS,
        capacity: int = MAX_SESSIONS,
        clock: Any = time.monotonic,
    ) -> None:
        self._max_age = float(max_age_seconds)
        self._capacity = capacity
        self._clock = clock
        self._lock = threading.Lock()
        # Insertion order equals expiry order, because every session lives max_age.
        self._sessions: dict[str, tuple[str, float]] = {}

    @staticmethod
    def _key(value: str) -> str:
        return hashlib.sha256(value.encode("ascii")).hexdigest()

    def __len__(self) -> int:
        with self._lock:
            return len(self._sessions)

    def create(self, username: str) -> str:
        value = secrets.token_urlsafe(32)
        key = self._key(value)
        now = self._clock()
        with self._lock:
            while self._sessions:
                oldest = next(iter(self._sessions))
                if self._sessions[oldest][1] > now and len(self._sessions) < self._capacity:
                    break
                del self._sessions[oldest]
            self._sessions[key] = (username, now + self._max_age)
        return value

    def lookup(self, value: str) -> str | None:
        key = self._key(value)
        now = self._clock()
        with self._lock:
            entry = self._sessions.get(key)
            if entry is None:
                return None
            if entry[1] <= now:
                del self._sessions[key]
                return None
            return entry[0]

    def drop(self, value: str) -> None:
        key = self._key(value)
        with self._lock:
            self._sessions.pop(key, None)


class LoginThrottle:
    """Failed logins per client address: `limit` failures within `window` lock it out.

    The lockout lasts `lock_seconds` from the failure that reached the limit. The table
    is bounded: at capacity the address that failed least recently is dropped.
    """

    def __init__(
        self,
        *,
        limit: int = LOGIN_FAILURE_LIMIT,
        window_seconds: float = LOGIN_WINDOW_SECONDS,
        lock_seconds: float = LOGIN_LOCK_SECONDS,
        capacity: int = MAX_THROTTLED_ADDRESSES,
        clock: Any = time.monotonic,
    ) -> None:
        self._limit = limit
        self._window = float(window_seconds)
        self._lock_seconds = float(lock_seconds)
        self._capacity = capacity
        self._clock = clock
        self._lock = threading.Lock()
        self._entries: dict[str, tuple[list[float], float]] = {}

    def retry_after(self, address: str) -> int:
        """Whole seconds until the address may try again; 0 when it is not locked out."""
        now = self._clock()
        with self._lock:
            entry = self._entries.get(address)
            if entry is None or entry[1] <= now:
                return 0
            return max(1, math.ceil(entry[1] - now))

    def record_failure(self, address: str) -> None:
        now = self._clock()
        with self._lock:
            failures, locked_until = self._entries.pop(address, ([], 0.0))
            failures = [moment for moment in failures if now - moment < self._window]
            failures.append(now)
            if len(failures) >= self._limit:
                failures, locked_until = [], now + self._lock_seconds
            self._entries[address] = (failures, locked_until)
            while len(self._entries) > self._capacity:
                del self._entries[next(iter(self._entries))]

    def reset(self, address: str) -> None:
        with self._lock:
            self._entries.pop(address, None)


# --------------------------------------------------------------------------- page


def _esc(value: Any) -> str:
    return html.escape("" if value is None else str(value), quote=True)


def _format_number(value: float | int) -> str:
    if isinstance(value, float) and not value.is_integer():
        return f"{value:.3f}".rstrip("0").rstrip(".")
    return str(int(value))


def _format_duration(seconds: float) -> str:
    if seconds < 60:
        return f"{_format_number(round(seconds, 1))} s"
    minutes, secs = divmod(int(round(seconds)), 60)
    hours, minutes = divmod(minutes, 60)
    days, hours = divmod(hours, 24)
    if days:
        return f"{days} d {hours} h"
    if hours:
        return f"{hours} h {minutes} min"
    return f"{minutes} min {secs} s"


def _plural(count: int, word: str) -> str:
    return f"{count} {word}{'' if count == 1 else 's'}"


def _short_number(value: int) -> str:
    """84k, 1.2M: at most three figures, for a count a person scans."""
    if value < 1000:
        return str(value)
    scaled = float(value)
    text, suffix = "", ""
    for suffix in ("k", "M", "G", "T"):
        scaled /= 1000
        text = f"{scaled:.1f}" if scaled < 10 else f"{scaled:.0f}"
        if float(text) < 1000:
            break
    return text.removesuffix(".0") + suffix


def _percent(value: float | None, maximum: float | None) -> int | None:
    """``value`` as a whole percent of ``maximum``, 0..100; None when nothing was measured."""
    if value is None:
        return None
    if maximum is None or maximum <= 0:
        return 0
    share = 100 * value / maximum
    return max(0, min(100, round(share))) if math.isfinite(share) else 0


def _meter(percent: int | None) -> str:
    # The width is an integer computed here, never a stored value.
    if percent is None:
        return '<span class="meter meter-none" aria-hidden="true"></span>'
    return f'<span class="meter" aria-hidden="true"><i style="width:{percent}%"></i></span>'


def _state(status: Any) -> str:
    """The status as a word with four small bars; a rejected problem shows Declined alone."""
    key = str(status)
    word = STATUS_WORDS.get(key)
    if word is None:
        return f'<span class="state">{_esc(status)}</span>'
    if key not in STATUS_STEPS:
        return f'<span class="state state-{key}">{_esc(word)}</span>'
    at = STATUS_STEPS.index(key)
    bars = "".join('<i class="on"></i>' if n <= at else "<i></i>" for n in range(len(STATUS_STEPS)))
    return (
        f'<span class="state state-{key}"><span class="track" aria-hidden="true">{bars}</span>'
        f"{_esc(word)}</span>"
    )


def _stepper(status: Any) -> str:
    key = str(status)
    if key not in STATUS_STEPS:
        return _state(status)
    at = STATUS_STEPS.index(key)
    items = []
    for number, step in enumerate(STATUS_STEPS):
        if number < at:
            marks = ' class="done"'
        elif number == at:
            marks = ' class="now" aria-current="step"'
        else:
            marks = ""
        items.append(f"<li{marks}><b></b>{_esc(STATUS_WORDS[step])}</li>")
    return f'<ol class="stepper">{"".join(items)}</ol>'


def _panel_head(title: str, note: str = "", heading_id: str = "") -> str:
    id_attr = f' id="{_esc(heading_id)}"' if heading_id else ""
    note_html = f'<span class="muted small">{_esc(note)}</span>' if note else ""
    return f'<div class="panel-head"><h2{id_attr}>{_esc(title)}</h2>{note_html}</div>'


def _confirmation_html(problem: Mapping[str, Any]) -> str:
    """The confirmations panel: one item per stored verdict, worded for people."""
    items = []
    for item in problem["confirmation_details"]:
        verdict = str(item["verdict"])
        word, css_class = VERDICT_WORDS.get(verdict, (verdict, "na"))
        items.append(
            f'<li class="{css_class}"><b>{_esc(word)}</b> {_esc(item["hub_id"])} '
            f'<span class="ver">{_esc(item["version"])}</span></li>'
        )
    note = "does the fix work on each hub"
    if problem["confirmation_details_truncated"]:
        items.append('<li class="na"><b>&hellip;</b> more are not shown</li>')
        note += ", list truncated"
    body = (
        f'<ul class="checks">{"".join(items)}</ul>'
        if items
        else '<p class="muted">No hub has confirmed or denied the fix yet.</p>'
    )
    return f'<section class="panel">{_panel_head("Confirmations", note)}{body}</section>'


def _severity_chip(severity: str) -> str:
    # The class comes from a fixed table, never from the stored value itself.
    css_class = SEVERITY_CHIP_CLASSES.get(severity.strip().lower(), "sev-other")
    return f'<span class="chip {css_class}">{_esc(severity)}</span>'


def _problem_cost(problem: Mapping[str, Any], maximum: float | None) -> str:
    seconds = problem["lost_seconds"]
    if seconds is None:
        return (
            f"<strong>Not measured</strong>{_meter(None)}"
            '<span class="small muted">no numbers sent</span>'
        )
    tokens = problem["lost_tokens"]
    text = "" if tokens is None else f"{_short_number(int(tokens))} tokens"
    title = "" if tokens is None else f' title="{_esc(f"{int(tokens):,} tokens")}"'
    if problem["unmeasured_count"]:
        text += f" \u00b7 +{problem['unmeasured_count']} not measured"
    return (
        f"<strong>{_esc(_format_duration(seconds))}</strong>"
        f"{_meter(_percent(seconds, maximum))}"
        f'<span class="small muted"{title}>{_esc(text)}</span>'
    )


def _problem_row(problem: Mapping[str, Any], maximum: float | None = None) -> str:
    chip_class = SEVERITY_CHIP_CLASSES.get(problem["severity"].strip().lower(), "sev-other")
    edge = SEVERITY_EDGE_CLASSES.get(chip_class)
    classes = f"problem {edge}" if edge else "problem"
    side = (
        f"{_plural(problem['evidence_count'], 'report')} from "
        f"{_plural(problem['hub_count'], 'hub')}"
    )
    if problem["status"] == "fixed" and problem["fixed_in_version"]:
        side += f" \u00b7 in {problem['fixed_in_version']}"
    return (
        f'<li class="{classes}"><div class="p-main">'
        f'<div class="p-title">{_problem_link(problem["id"], problem["title"])}</div>'
        f'<div class="p-meta">{_severity_chip(problem["severity"])}'
        f'<code>{_esc(problem["tool"])}</code><span>{_esc(problem["kind"])}</span></div></div>'
        f'<div class="p-cost">{_problem_cost(problem, maximum)}</div>'
        f'<div class="p-side">{_state(problem["status"])}'
        f'<span class="small muted">{_esc(side)}</span></div></li>'
    )


def _parse_utc(value: Any) -> datetime | None:
    try:
        return datetime.strptime(str(value), "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def _age_text(then: Any, now: Any) -> str:
    """How long before ``now`` the instant ``then`` was, as short text; '' when unreadable."""
    start, end = _parse_utc(then), _parse_utc(now)
    if start is None or end is None:
        return ""
    seconds = max(0, int((end - start).total_seconds()))
    if seconds < 60:
        return f"{seconds} s ago"
    if seconds < 3600:
        return f"{seconds // 60} min ago"
    if seconds < 86400:
        return f"{seconds // 3600} h ago"
    return f"{seconds // 86400} d ago"


def _updated_text(now: Any) -> str:
    moment = _parse_utc(now)
    return str(now) if moment is None else moment.strftime("%Y-%m-%d %H:%M UTC")


def _hub_state(last_seen: Any, now: Any) -> str:
    """``on``, ``idle`` or ``off`` from how long ago the hub was seen; unreadable is off."""
    seen, current = _parse_utc(last_seen), _parse_utc(now)
    if seen is None or current is None:
        return "off"
    age = max(0.0, (current - seen).total_seconds())
    if age <= HUB_ONLINE_SECONDS:
        return "on"
    if age <= HUB_IDLE_SECONDS:
        return "idle"
    return "off"


def _newest_version(versions: Sequence[Any]) -> tuple[int, int, int] | None:
    """The highest X.Y.Z among ``versions``; anything else is not comparable and ignored."""
    parsed = [found for found in map(_version_tuple, map(str, versions)) if found is not None]
    return max(parsed, default=None)


def _version_badge(version: Any, newest: tuple[int, int, int] | None) -> str:
    parsed = _version_tuple(str(version))
    if parsed is not None and newest is not None and parsed < newest:
        return (
            f'<span class="ver ver-old" title="{_esc(HUB_OLD_VERSION_HINT)}">'
            f"{_esc(version)} &uarr;</span>"
        )
    return f'<span class="ver">{_esc(version)}</span>'


def _hub_counts(hub: Mapping[str, Any], now: str) -> str:
    """The counts a hub sent as a small list; a missing key is left out, never made up."""
    status = hub.get("status")
    cells = ""
    if isinstance(status, Mapping):
        cells = "".join(
            f"<div><dt>{_esc(HUB_STATUS_LABELS[key])}</dt><dd>{_esc(int(status[key]))}</dd></div>"
            for key in HUB_STATUS_KEYS
            if key in status
        )
    if not cells:
        return '<p class="small muted nostatus">No status sent yet</p>'
    age = _age_text(hub.get("status_at"), now)
    title = f' title="{_esc("Counts sent " + age)}"' if age else ""
    return f'<dl class="counts"{title}>{cells}</dl>'


def _hub_row(
    hub: Mapping[str, Any], now: str, newest: tuple[int, int, int] | None = None
) -> str:
    state = _hub_state(hub["last_seen"], now)
    seen = _age_text(hub["last_seen"], now) or str(hub["last_seen"])
    return (
        f'<li class="hub hub-{state}"><div class="hub-top">'
        '<span class="dot" aria-hidden="true"></span>'
        f'<strong class="hub-name" title="{_esc(hub["hub_id"])}">{_esc(hub["label"])}</strong>'
        f'{_version_badge(hub["version"], newest)}</div>'
        f'<div class="small muted">{HUB_STATES[state]} &middot; seen {_esc(seen)}</div>'
        f"{_hub_counts(hub, now)}</li>"
    )


def _tile(
    label: str, value: str, note: str, cls: str = "", *, title: str = "", dot: bool = False
) -> str:
    # ``cls`` is always a literal chosen in this file, never a stored value.
    cls_attr = f" {cls}" if cls else ""
    title_attr = f' title="{_esc(title)}"' if title else ""
    dot_html = '<span class="dot dot-on" aria-hidden="true"></span>' if dot else ""
    return (
        f'<div class="tile{cls_attr}"{title_attr}><div class="tile-label">{_esc(label)}</div>'
        f'<div class="tile-value">{_esc(value)}</div>'
        f'<div class="tile-note">{dot_html}{_esc(note)}</div></div>'
    )


def _summary_tiles(summary: Mapping[str, Any], online: int = 0, hubs_cut: bool = False) -> str:
    measured = summary["measured_reports"]
    lost_seconds = summary["lost_seconds"]
    lost_tokens = summary["lost_tokens"]
    by_status = summary["problems_by_status"]
    waiting = ", ".join(
        f"{by_status[status]} {STATUS_WORDS[status].lower()}"
        for status in OPEN_STATUSES
        if by_status.get(status)
    )
    tiles = (
        _tile(
            "Known hubs",
            str(summary["hubs"]),
            f"{'at least ' if hubs_cut else ''}{online} online now",
            "t-hubs",
            dot=online > 0,
        ),
        _tile("Open problems", str(summary["open_problems"]), waiting or "nothing waits"),
        _tile(
            "Measured lost time",
            "none measured" if lost_seconds is None else _format_duration(lost_seconds),
            f"summed over {_plural(measured, 'measured report')}",
        ),
        _tile(
            "Lost tokens",
            "none measured" if lost_tokens is None else _short_number(lost_tokens),
            "summed over measured reports only",
            title="" if lost_tokens is None else f"{lost_tokens:,} tokens",
        ),
    )
    return f'<section class="tiles" aria-label="Summary">{"".join(tiles)}</section>'


def _status_pills(active: str, summary: Mapping[str, Any]) -> str:
    counts = {**summary["problems_by_status"], STATUS_FILTER_OPEN: summary["open_problems"]}
    links = []
    for name in STATUS_PILL_ORDER:
        current = ' aria-current="page"' if name == active else ""
        links.append(
            f'<li><a class="pill" href="/?status={_esc(name)}"{current}>'
            f'{_esc(STATUS_PILL_WORDS[name])} <span>{_esc(counts.get(name, 0))}</span></a></li>'
        )
    return (
        '<nav aria-label="Filter problems by status">'
        f'<ul class="pills">{"".join(links)}</ul></nav>'
    )


def _tab(href: str, name: str, active: str) -> str:
    # Both come from TOP_TABS, never from a stored value.
    current = ' aria-current="page"' if name == active else ""
    return f'<a href="{href}"{current}>{name}</a>'


def _top_bar(user: str, active: str = "") -> str:
    tabs = "".join(_tab(href, name, active) for href, name in TOP_TABS)
    initial = _esc(user[:1].upper() or "?")
    return (
        '<header class="top"><div class="top-in"><h1 class="brand">'
        f'{LOGO_SVG}<span>AIWorkHub <b>Exchange</b></span></h1>'
        f'<nav class="tabs" aria-label="Pages">{tabs}</nav>'
        f'<div class="who"><span class="avatar" aria-hidden="true">{initial}</span>'
        f'<span class="who-name">Signed in as <strong>{_esc(user)}</strong></span>'
        '<form method="post" action="/logout">'
        '<button class="btn" type="submit">Log out</button></form></div></div></header>'
    )


def _html_document(
    title: str, body: str, *, body_class: str = "", refresh: bool = False
) -> str:
    class_attr = f' class="{_esc(body_class)}"' if body_class else ""
    refresh_tag = (
        f'<meta http-equiv="refresh" content="{REFRESH_SECONDS}">' if refresh else ""
    )
    return (
        "<!DOCTYPE html>\n"
        '<html lang="en"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width, initial-scale=1">'
        f'<meta name="color-scheme" content="light dark">{refresh_tag}'
        f"<title>{_esc(title)}</title><style>{PAGE_CSS}</style></head>"
        f"<body{class_attr}>{body}</body></html>\n"
    )


def _page_href(status_filter: str, limit: int, offset: int) -> str:
    return (
        f"/?status={_esc(status_filter)}&amp;limit={limit}"
        f"&amp;offset={min(offset, MAX_PAGE_OFFSET)}"
    )


def _pager(problems: Mapping[str, Any], status_filter: str) -> str:
    """Previous and next links; empty when everything fits on this one page."""
    limit = int(problems.get("limit", DEFAULT_PAGE_LIMIT))
    offset = int(problems.get("offset", 0))
    links = []
    if offset > 0:
        href = _page_href(status_filter, limit, max(0, offset - limit))
        links.append(f'<li><a class="pill" href="{href}" rel="prev">&larr; Previous page</a></li>')
    if problems["truncated"]:
        href = _page_href(status_filter, limit, offset + limit)
        links.append(f'<li><a class="pill" href="{href}" rel="next">Next page &rarr;</a></li>')
    if not links:
        return ""
    return (
        '<nav aria-label="Problem pages">'
        f'<ul class="pills pager">{"".join(links)}</ul></nav>'
    )


def _empty_problems(status_filter: str) -> str:
    if status_filter == STATUS_FILTER_OPEN:
        headline = "No open problems."
        hint = "Hubs send a report when AIWorkHub itself gets in the way. It appears here at once."
    else:
        word = STATUS_WORDS.get(status_filter, status_filter)
        headline = f"No problems with status {word}."
        hint = "Nothing has this status right now."
    return (
        f'<div class="empty">{LOGO_SVG}<strong>{_esc(headline)}</strong><p>{_esc(hint)}</p></div>'
    )


def render_page(
    hubs: Mapping[str, Any],
    problems: Mapping[str, Any],
    summary: Mapping[str, Any],
    now: str,
    *,
    user: str,
    status_filter: str = STATUS_FILTER_OPEN,
) -> str:
    listed = problems["problems"]
    hub_list = hubs["hubs"]
    newest = _newest_version([hub["version"] for hub in hub_list])
    online = sum(1 for hub in hub_list if _hub_state(hub["last_seen"], now) == "on")
    # The cost bars are relative to the most expensive problem on this page.
    maximum = max(
        (item["lost_seconds"] for item in listed if item["lost_seconds"] is not None),
        default=None,
    )
    if listed:
        rows = "".join(_problem_row(item, maximum) for item in listed)
        problem_list = (
            f'<ol class="problems">{rows}</ol>'
            f"{_pager(problems, status_filter)}"
            '<p class="muted small">Ranked by summed measured lost time, then lost tokens, '
            "then number of reports. Unmeasured reports are counted, never summed.</p>"
        )
    else:
        problem_list = _empty_problems(status_filter) + _pager(problems, status_filter)
    problems_note = f"most expensive first, {len(listed)} shown"
    if problems["truncated"]:
        problems_note += ", more on the next page"
    hubs_note = (
        f"{len(hub_list)} shown, list truncated" if hubs["truncated"] else f"{len(hub_list)} known"
    )
    hub_cards = (
        f'<ul class="hubs">{"".join(_hub_row(hub, now, newest) for hub in hub_list)}</ul>'
        if hub_list
        else '<p class="muted small">No hubs yet.</p>'
    )
    body = (
        _top_bar(user, "Problems")
        + "<main>"
        + _summary_tiles(summary, online, bool(hubs["truncated"]))
        + '<div class="cols"><section class="panel" aria-labelledby="problems-heading">'
        + _panel_head("Problems", problems_note, "problems-heading")
        + _status_pills(status_filter, summary)
        + problem_list
        + '</section><section class="panel" aria-labelledby="hubs-heading">'
        + _panel_head("Hubs", hubs_note, "hubs-heading")
        + hub_cards
        + "</section></div>"
        + f'<footer class="muted small">Updated {_esc(_updated_text(now))}. '
        f"This page refreshes every {REFRESH_SECONDS} seconds.</footer></main>"
    )
    return _html_document("AIWorkHub Exchange", body, refresh=True)


def _problem_link(problem_id: Any, title: Any) -> str:
    return f'<a href="/problems/{_esc(problem_id)}">{_esc(title)}</a>'


def _evidence_row(case: Mapping[str, Any], now: str = "") -> str:
    conditions = "".join(
        f'<span class="kv"><b>{_esc(key)}</b>{_esc(value)}</span>'
        for key, value in case["conditions"].items()
    ) or '<span class="muted">none</span>'
    cost = case["cost"]
    if cost is None:
        cost_cell = '<td class="num"><span class="muted">Not measured</span></td>'
    else:
        tokens = f"{int(cost['lost_tokens']):,} tokens"
        cost_cell = (
            f'<td class="num" title="{_esc(tokens)}">'
            f"{_esc(_format_duration(cost['lost_seconds']))}</td>"
        )
    occurrences = case["occurrences"]
    seen = (
        '<span class="muted">n/a</span>'
        if occurrences is None
        else _esc(_plural(int(occurrences), "time"))
    )
    created = case["created_at"]
    age = _age_text(created, now) or str(created)
    return (
        "<tr>"
        f"<td><strong>{_esc(case['hub_id'])}</strong></td>"
        f'<td><span class="ver">{_esc(case["version"])}</span></td>'
        f"<td>{conditions}</td><td class=\"num\">{seen}</td>{cost_cell}"
        f'<td class="nowrap" title="{_esc(created)}">{_esc(age)}</td>'
        "</tr>"
    )


def _version_history_row(item: Mapping[str, Any], maximum: float | None = None) -> str:
    # A version with no measured report shows "Not measured", never a 0.
    seconds = item["lost_seconds"]
    if seconds is None:
        meter = _meter(None)
        cost = '<span class="muted">Not measured</span>'
        cost_title = ""
    else:
        meter = _meter(_percent(seconds, maximum))
        cost = _esc(_format_duration(seconds))
        tokens = item["lost_tokens"]
        cost_title = "" if tokens is None else f' title="{_esc(f"{int(tokens):,} tokens")}"'
    occurrences = item["occurrences"]
    seen = (
        '<span class="muted">Not measured</span>'
        if occurrences is None
        else _esc(_plural(int(occurrences), "time"))
    )
    reports = (
        f"{_plural(item['reports'], 'report')}, {item['measured_reports']} measured, "
        f"{item['unmeasured_reports']} without numbers"
    )
    sample = (
        "" if item["sample"] == "sufficient" else '<span class="muted small">small sample</span>'
    )
    return (
        f'<tr><th scope="row"><span class="ver">{_esc(item["version"])}</span></th>'
        f'<td class="grow">{meter}</td><td class="num"{cost_title}>{cost}</td>'
        f'<td class="num" title="{_esc(reports)}">{seen}</td><td>{sample}</td></tr>'
    )


def render_problem_page(detail: Mapping[str, Any], now: str, *, user: str) -> str:
    problem = detail["problem"]
    cases = detail["evidence_cases"]
    history = detail["version_history"]
    is_measured = problem["lost_seconds"] is not None
    tokens = problem["lost_tokens"]
    facts = (
        _tile(
            "Lost time",
            _format_duration(problem["lost_seconds"]) if is_measured else "Not measured",
            "summed, measured" if is_measured else "no report sent numbers",
        ),
        _tile(
            "Lost tokens",
            _short_number(tokens) if tokens is not None else "Not measured",
            "summed, measured" if tokens is not None else "no report sent numbers",
            title="" if tokens is None else f"{tokens:,} tokens",
        ),
        _tile(
            "Reports",
            str(problem["evidence_count"]),
            f"{problem['measured_count']} measured, {problem['unmeasured_count']} without numbers",
        ),
        _tile("Hubs affected", str(problem["hub_count"]), "hubs that reported it"),
    )
    maximum = max(
        (item["lost_seconds"] for item in history if item["lost_seconds"] is not None),
        default=None,
    )
    history_note = (
        f"lost time over all reports; fewer than {MIN_VERSION_OCCURRENCES} measured "
        "occurrences is a small sample"
    )
    if detail["version_history_truncated"]:
        history_note += ", oldest versions omitted"
    history_body = (
        '<div class="table-wrap"><table class="bars"><thead><tr><th>Version</th>'
        '<th>Lost time</th><th></th><th class="num">Seen</th><th></th></tr></thead>'
        f"<tbody>{''.join(_version_history_row(item, maximum) for item in history)}</tbody>"
        "</table></div>"
        if history
        else '<p class="muted">No reports.</p>'
    )
    cases_note = _plural(len(cases), "report") + (
        ", list truncated" if detail["evidence_truncated"] else ""
    )
    evidence_body = (
        '<div class="table-wrap"><table><thead><tr><th>Hub</th><th>Version</th>'
        '<th>Conditions</th><th class="num">Seen</th><th class="num">Lost time</th>'
        "<th>Reported</th></tr></thead>"
        f"<tbody>{''.join(_evidence_row(case, now) for case in cases)}</tbody></table></div>"
        if cases
        else '<p class="muted">No evidence cases.</p>'
    )
    quotes = "".join(
        f'<figure class="quote"><blockquote>{_esc(case["opinion"])}</blockquote>'
        f'<figcaption>{_esc(case["hub_id"])} <span class="ver">{_esc(case["version"])}</span>'
        "</figcaption></figure>"
        for case in cases
        if case["opinion"]
    ) or '<p class="muted">No suggestion was reported.</p>'
    related = "".join(
        f"<li>{_problem_link(item['id'], item['title'])} {_state(item['status'])}</li>"
        for item in detail["related_problems"]
    )
    related_body = (
        f'<ul class="links">{related}</ul>'
        if related
        else '<p class="muted">No known related problems.</p>'
    )
    related_note = "more are not shown" if detail.get("related_truncated") else ""
    signature = str(problem["signature"])
    body = (
        _top_bar(user, "Problems")
        + '<main class="narrow"><p class="crumb"><a href="/">&larr; Open problems</a></p>'
        + '<section class="panel hero"><div class="p-meta">'
        + _severity_chip(problem["severity"])
        + f"<code>{_esc(problem['tool'])}</code><span>{_esc(problem['kind'])}</span></div>"
        + f'<h2 class="hero-title">{_esc(problem["title"])}</h2>'
        + _stepper(problem["status"])
        + (
            f'<p class="small muted">Fixed in {_esc(problem["fixed_in_version"])}</p>'
            if problem["status"] == "fixed" and problem["fixed_in_version"]
            else ""
        )
        + "</section>"
        + f'<section class="tiles" aria-label="Summary">{"".join(facts)}</section>'
        + '<section class="panel">'
        + _panel_head("Cost by AIWorkHub version", history_note)
        + history_body
        + "</section>"
        + _confirmation_html(problem)
        + '<section class="panel">'
        + _panel_head("Evidence", cases_note)
        + evidence_body
        + "</section>"
        + '<section class="panel">'
        + _panel_head("Suggestions", "what the reporting model thinks; not evidence")
        + quotes
        + "</section>"
        + '<section class="panel">'
        + _panel_head("Related problems", related_note)
        + related_body
        + "</section>"
        + f'<footer class="muted small">Signature <code title="{_esc(signature)}">'
        f"{_esc(signature[:12])}</code>. Updated {_esc(_updated_text(now))}.</footer></main>"
    )
    return _html_document(f"Problem {problem['id']} - AIWorkHub Exchange", body)


def _hub_versions_row(
    hub: Mapping[str, Any], newest: tuple[int, int, int] | None = None
) -> str:
    if not hub["comparable"]:
        cell = (
            '<p class="uptodate">This version is not X.Y.Z, so it cannot compare with a '
            "fix.</p>"
        )
    elif not hub["problems"]:
        cell = '<p class="uptodate">No reported problem is waiting for an update here.</p>'
    else:
        links = "".join(
            f"<li>{_problem_link(item['id'], item['title'])} "
            f'<span class="ver">{_esc(item["fixed_in_version"])}</span></li>'
            for item in hub["problems"]
        )
        cell = f'<p class="small muted">Fixed by an update:</p><ul class="links">{links}</ul>'
    # The view carries no last-seen time, so the card shows no Online/Idle/Offline state or dot.
    return (
        '<li class="hub hub-wide"><div class="hub-top">'
        f'<strong class="hub-name" title="{_esc(hub["hub_id"])}">{_esc(hub["label"])}</strong>'
        f'{_version_badge(hub["version"], newest)}</div>{cell}</li>'
    )


def render_versions_page(view: Mapping[str, Any], now: str, *, user: str) -> str:
    hub_list = view["hubs"]
    newest = _newest_version([hub["version"] for hub in hub_list])
    notes = [_plural(len(hub_list), "hub")]
    if newest is not None:
        notes.append("newest in use: " + ".".join(str(part) for part in newest))
    if view["truncated"]:
        notes.append("list truncated")
    cards = (
        f'<ul class="hubs hubs-wide">{"".join(_hub_versions_row(hub, newest) for hub in hub_list)}</ul>'
        if hub_list
        else '<p class="muted">No hubs yet.</p>'
    )
    body = (
        _top_bar(user, "Versions")
        + '<main class="narrow"><section class="panel">'
        + _panel_head("Versions", ", ".join(notes))
        + '<p class="muted">For each hub: the problems it reported that a newer version '
        "already fixes.</p>"
        + cards
        + "</section>"
        + f'<footer class="muted small">Updated {_esc(_updated_text(now))}.</footer></main>'
    )
    return _html_document("Versions - AIWorkHub Exchange", body)


def render_login_page(*, accounts: str, error: str | None = None, username: str = "") -> str:
    notice = ""
    if accounts == ACCOUNTS_MISSING:
        notice = (
            '<div class="notice"><p><strong>No account exists yet.</strong> Create one on '
            "the server machine, then sign in here:</p>"
            f"<pre><code>{_esc(SET_PASSWORD_COMMAND)}</code></pre></div>"
        )
    elif accounts == ACCOUNTS_UNREADABLE:
        notice = (
            '<div class="notice"><p><strong>The account file cannot be read.</strong> '
            "Every login is refused until it is fixed; the server log names the cause.</p>"
            "</div>"
        )
    alert = f'<p class="alert" role="alert">{_esc(error)}</p>' if error else ""
    body = (
        f'<main class="login"><div class="login-art" aria-hidden="true">{LOGO_SVG}</div>'
        f'<div class="card"><h1 class="brand">{LOGO_SVG}<span>AIWorkHub <b>Exchange</b></span></h1>'
        '<p class="muted">Sign in to see what your hubs report.</p>'
        f"{notice}{alert}"
        '<form class="login-form" method="post" action="/login">'
        '<label for="username">Username</label>'
        '<input id="username" name="username" type="text" autocomplete="username" '
        f'autocapitalize="none" spellcheck="false" maxlength="{USERNAME_MAX_CHARS}" '
        f'required autofocus value="{_esc(username[:USERNAME_MAX_CHARS])}">'
        '<label for="password">Password</label>'
        '<input id="password" name="password" type="password" '
        f'autocomplete="current-password" maxlength="{MAX_PASSWORD_CHARS}" required>'
        '<button class="btn btn-primary" type="submit">Sign in</button></form>'
        '<p class="muted small">Hubs use their own key. It never opens this page.</p>'
        "</div></main>"
    )
    return _html_document("Sign in - AIWorkHub Exchange", body, body_class="center")


# --------------------------------------------------------------------------- HTTP


def token_matches(header_values: Sequence[str] | None, token: bytes) -> bool:
    """Accept exactly one Authorization header of the form Bearer <token>.

    HTTP Basic is refused: a browser caches Basic credentials and re-sends them on
    cross-site requests (ambient authority), and the token is for hubs, never people.
    """
    if not header_values or len(header_values) != 1:
        return False
    scheme, _, credentials = header_values[0].strip().partition(" ")
    try:
        credential_bytes = credentials.strip().encode("ascii")
    except UnicodeEncodeError:
        return False
    return scheme.lower() == "bearer" and hmac.compare_digest(credential_bytes, token)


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

    # Every other method still passes the gate first (the Bearer token under /api/, a
    # login session elsewhere) and then answers 404, instead of http.server's
    # unauthenticated 501.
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
        parts = urlsplit(self.path)
        route = parts.path
        if route == "/api" or route.startswith("/api/"):
            self._route_api(method, route, parts.query)
        else:
            self._route_html(method, route, parts.query)

    @staticmethod
    def _parse_query(raw: str) -> dict[str, list[str]]:
        try:
            return parse_qs(raw, keep_blank_values=True, max_num_fields=MAX_QUERY_FIELDS)
        except ValueError as exc:
            raise _bad(f"invalid query string: {exc}") from None

    def _route_api(self, method: str, route: str, raw_query: str) -> None:
        # The machine API takes the hub token as an explicit Bearer header only. A browser
        # never attaches that header by itself, so no cross-site request can carry it, and
        # a login session cookie never opens the API.
        if not token_matches(self.headers.get_all("Authorization"), self.server.token):
            raise RequestError(
                HTTPStatus.UNAUTHORIZED,
                "unauthorized",
                "a valid token is required: 'Authorization: Bearer <token>'; tokens in the "
                "query string and session cookies are never accepted here",
                {"WWW-Authenticate": AUTH_CHALLENGE_HEADER},
            )
        query = self._parse_query(raw_query)
        store = self.server.store
        if method == "GET" and route == "/api/v1/problems":
            self._only_query(query, ("status", "limit", "offset"))
            status = self._single_choice(query, "status", PROBLEM_STATUSES)
            limit, offset = self._paging(query)
            self._send_json(
                HTTPStatus.OK, store.list_problems(status, limit=limit, offset=offset)
            )
        elif method == "GET" and (match := PROBLEM_DETAIL_RE.fullmatch(route)):
            self._only_query(query, ())
            self._send_json(HTTPStatus.OK, store.problem_detail(_problem_id(match.group(1))))
        elif method == "GET" and route == "/api/v1/versions":
            self._only_query(query, ())
            self._send_json(HTTPStatus.OK, store.versions_view())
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

    def _route_html(self, method: str, route: str, raw_query: str) -> None:
        if route == "/login" and method in ("GET", "POST"):
            self._only_query(self._parse_query(raw_query), ())
            if method == "POST":
                self._login()
            elif self._session_user() is not None:
                self._redirect("/")
            else:
                self._send_html(HTTPStatus.OK, render_login_page(accounts=self._users()[1]))
            return
        if route == "/logout" and method == "POST":
            self._only_query(self._parse_query(raw_query), ())
            self._logout()
            return
        user = self._session_user()
        if user is None:
            # Every other page needs a login session; the hub token never opens HTML.
            self._redirect("/login")
            return
        if method == "GET" and route == "/":
            query = self._parse_query(raw_query)
            self._only_query(query, ("status", "limit", "offset"))
            status_filter = self._single_choice(query, "status", STATUS_FILTERS)
            if status_filter not in OPEN_STATUSES:
                status_filter = STATUS_FILTER_OPEN
            limit, offset = self._paging(query)
            store = self.server.store
            problems = store.list_problems(
                OPEN_STATUSES if status_filter == STATUS_FILTER_OPEN else status_filter,
                limit=limit,
                offset=offset,
            )
            page = render_page(
                store.list_hubs(),
                problems,
                store.summary(),
                _utc_now(),
                user=user,
                status_filter=status_filter,
            )
            self._send_html(HTTPStatus.OK, page)
        elif method == "GET" and route == "/versions":
            self._only_query(self._parse_query(raw_query), ())
            view = self.server.store.versions_view()
            self._send_html(HTTPStatus.OK, render_versions_page(view, _utc_now(), user=user))
        elif method == "GET" and (match := PROBLEM_PAGE_RE.fullmatch(route)):
            self._only_query(self._parse_query(raw_query), ())
            detail = self.server.store.problem_detail(_problem_id(match.group(1)))
            self._send_html(HTTPStatus.OK, render_problem_page(detail, _utc_now(), user=user))
        else:
            raise _not_found(f"no route for {method} {route[:MAX_ROUTE_ECHO_CHARS]}")

    # -- browser login

    def _session_cookie(self) -> str | None:
        raw = self.headers.get_all("Cookie") or []
        if not raw:
            return None
        jar: SimpleCookie = SimpleCookie()
        try:
            jar.load("; ".join(raw))
        except CookieError:
            return None
        morsel = jar.get(SESSION_COOKIE)
        if morsel is None or SESSION_VALUE_RE.fullmatch(morsel.value) is None:
            return None
        return morsel.value

    def _session_user(self) -> str | None:
        cookie = self._session_cookie()
        return None if cookie is None else self.server.sessions.lookup(cookie)

    def _users(self) -> tuple[Mapping[str, Any], str]:
        """users.json and its state; an unusable file fails closed (no account matches)."""
        try:
            users = load_users(users_path(self.server.store.data_dir))
        except UsersFileError as exc:
            sys.stderr.write(f"aiworkhub_exchange: every login is refused: {exc}\n")
            return {}, ACCOUNTS_UNREADABLE
        if users is None:
            return {}, ACCOUNTS_MISSING
        return users, ACCOUNTS_PRESENT

    def _login(self) -> None:
        form = self._read_form()
        username = _form_value(form, "username")
        password = _form_value(form, "password")
        address = str(self.client_address[0])
        throttle = self.server.throttle
        accepted = False
        accounts = ACCOUNTS_PRESENT
        with self.server.login_lock:
            retry_after = throttle.retry_after(address)
            if not retry_after:
                users, accounts = self._users()
                accepted = verify_login(users, username, password)
                if accepted:
                    throttle.reset(address)
                else:
                    throttle.record_failure(address)
        if retry_after:
            minutes = math.ceil(retry_after / 60)
            self._send_html(
                HTTPStatus.TOO_MANY_REQUESTS,
                render_login_page(
                    accounts=ACCOUNTS_PRESENT,
                    error=f"Too many failed logins from this address. Try again in "
                    f"{minutes} minute{'' if minutes == 1 else 's'}.",
                ),
                {"Retry-After": str(retry_after)},
            )
            return
        if not accepted:
            self._send_html(
                HTTPStatus.UNAUTHORIZED,
                render_login_page(
                    accounts=accounts, error=LOGIN_FAILED_MESSAGE, username=username
                ),
            )
            return
        cookie = self.server.sessions.create(username)
        self._redirect(
            "/",
            {
                "Set-Cookie": f"{SESSION_COOKIE}={cookie}; HttpOnly; SameSite=Strict; "
                f"Path=/; Max-Age={SESSION_MAX_AGE_SECONDS}"
            },
        )

    def _logout(self) -> None:
        cookie = self._session_cookie()
        if cookie is not None:
            self.server.sessions.drop(cookie)
        self._redirect(
            "/login",
            {"Set-Cookie": f"{SESSION_COOKIE}=; HttpOnly; SameSite=Strict; Path=/; Max-Age=0"},
        )

    @staticmethod
    def _single_choice(
        query: Mapping[str, list[str]], name: str, choices: Sequence[str]
    ) -> str | None:
        if name not in query:
            return None
        values = query[name]
        if len(values) != 1:
            raise _bad(f"{name} may be given once")
        return _choice(values[0], name, choices)

    @staticmethod
    def _single_int(
        query: Mapping[str, list[str]], name: str, default: int, low: int, high: int
    ) -> int:
        """One decimal integer in low..high; absent means default, anything else is a 400."""
        if name not in query:
            return default
        values = query[name]
        if len(values) != 1:
            raise _bad(f"{name} may be given once")
        raw = values[0]
        if PAGE_NUMBER_RE.fullmatch(raw) is None:
            raise _bad(f"{name} must be a non-negative integer of at most 10 digits")
        number = int(raw)
        if not low <= number <= high:
            raise _bad(f"{name} must be {low}..{high}; got {number}")
        return number

    @classmethod
    def _paging(cls, query: Mapping[str, list[str]]) -> tuple[int, int]:
        limit = cls._single_int(query, "limit", DEFAULT_PAGE_LIMIT, 1, MAX_PAGE_LIMIT)
        offset = cls._single_int(query, "offset", 0, 0, MAX_PAGE_OFFSET)
        return limit, offset

    @staticmethod
    def _only_query(query: Mapping[str, Any], allowed: Sequence[str]) -> None:
        unknown = sorted(set(query) - set(allowed))
        if unknown:
            raise _bad(
                "unknown query parameter(s): "
                f"{', '.join(unknown)[:MAX_ROUTE_ECHO_CHARS]}; tokens are never accepted there"
            )

    # -- request body

    def _read_body(self, media_type: str, max_bytes: int) -> bytes:
        """Read one Content-Length body of the given media type, at most max_bytes long."""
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
        if length > max_bytes:
            raise RequestError(
                HTTPStatus.REQUEST_ENTITY_TOO_LARGE,
                "payload_too_large",
                f"request body is {length} bytes; the limit is {max_bytes}",
            )
        content_type = self.headers.get("Content-Type") or ""
        if content_type.split(";", 1)[0].strip().lower() != media_type:
            raise RequestError(
                HTTPStatus.UNSUPPORTED_MEDIA_TYPE,
                "unsupported_media_type",
                f"Content-Type must be {media_type}, got "
                f"{content_type[:MAX_ROUTE_ECHO_CHARS]!r}",
            )
        self._body_consumed = True
        body = self.rfile.read(length)
        if len(body) != length:
            self.close_connection = True
            raise _bad(f"request body ended after {len(body)} of {length} bytes")
        return body

    def _read_json(self) -> Any:
        # Defense in depth against cross-site form posts: a browser form can only send
        # urlencoded, multipart or text/plain bodies, so anything but application/json
        # (parameters such as charset allowed) is refused, a missing Content-Type too.
        body = self._read_body("application/json", MAX_BODY_BYTES)
        try:
            return json.loads(body.decode("utf-8"), parse_constant=_reject_constant)
        except UnicodeDecodeError:
            raise _bad("request body is not UTF-8") from None
        except RecursionError:
            raise _bad("malformed JSON: nested too deeply") from None
        except ValueError as exc:
            raise _bad(f"malformed JSON: {exc}") from None

    def _read_form(self) -> dict[str, list[str]]:
        body = self._read_body("application/x-www-form-urlencoded", MAX_FORM_BYTES)
        try:
            return parse_qs(
                body.decode("ascii"),
                keep_blank_values=True,
                max_num_fields=MAX_FORM_FIELDS,
                encoding="utf-8",
                errors="strict",
            )
        except (UnicodeDecodeError, ValueError) as exc:
            raise _bad(f"malformed form body: {exc}") from None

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

    def _send_html(
        self, status: HTTPStatus, page: str, headers: Mapping[str, str] | None = None
    ) -> None:
        self._send(
            status,
            "text/html; charset=utf-8",
            page.encode("utf-8"),
            {**HTML_SECURITY_HEADERS, **(headers or {})},
        )

    def _redirect(self, location: str, headers: Mapping[str, str] | None = None) -> None:
        self._discard_body()
        self._send(
            HTTPStatus.SEE_OTHER,
            "text/html; charset=utf-8",
            b"",
            {**HTML_SECURITY_HEADERS, "Location": location, **(headers or {})},
        )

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


def default_max_connections() -> int:
    """Connection cap derived from the core count; request threads are IO-bound."""
    return max(MIN_MAX_CONNECTIONS, (os.cpu_count() or 1) * CONNECTIONS_PER_CPU)


def _busy_reply(limit: int) -> bytes:
    body = json.dumps(
        {
            "error": "server_busy",
            "reason": f"the server is at its limit of {limit} concurrent connections; retry shortly",
            "status": int(HTTPStatus.SERVICE_UNAVAILABLE),
        },
        sort_keys=True,
    ).encode("ascii")
    head = (
        "HTTP/1.1 503 Service Unavailable\r\n"
        "Content-Type: application/json\r\n"
        f"Content-Length: {len(body)}\r\n"
        "Retry-After: 1\r\n"
        "Cache-Control: no-store\r\n"
        "X-Content-Type-Options: nosniff\r\n"
        "Connection: close\r\n\r\n"
    )
    return head.encode("ascii") + body


class ExchangeServer(ThreadingHTTPServer):
    daemon_threads = True
    # HTTPServer sets SO_REUSEADDR, which on Windows lets a second server bind a port that is
    # already served; there the second bind must fail instead. POSIX keeps the quick restart.
    allow_reuse_address = os.name != "nt"

    def __init__(
        self,
        address: tuple[str, int],
        store: ExchangeStore,
        token: str,
        *,
        access_log: bool,
        max_connections: int | None = None,
    ) -> None:
        self.token = validate_token(token).encode("ascii")
        self.store = store
        self.access_log = access_log
        limit = default_max_connections() if max_connections is None else max_connections
        if isinstance(limit, bool) or not isinstance(limit, int) or not (
            1 <= limit <= MAX_CONNECTIONS_LIMIT
        ):
            raise ValueError(f"max_connections must be 1..{MAX_CONNECTIONS_LIMIT}; got {limit!r}")
        self.max_connections = limit
        # One slot per connection thread: taken in process_request (the accept loop),
        # given back when the connection thread ends. Never blocks the accept loop.
        self._connection_slots = threading.BoundedSemaphore(limit)
        self._busy_reply = _busy_reply(limit)
        # Browser login state lives in this process only: a restart logs everyone out.
        self.sessions = SessionStore()
        self.throttle = LoginThrottle()
        # One login check at a time: the throttle decision, the PBKDF2 run and the
        # failure count form one step, so parallel guesses cannot pass the limit, and
        # login floods cost one CPU core at most.
        self.login_lock = threading.Lock()
        super().__init__(address, ExchangeRequestHandler)

    def process_request(self, request: Any, client_address: Any) -> None:
        if not self._connection_slots.acquire(blocking=False):
            self._refuse_busy(request)
            return
        try:
            super().process_request(request, client_address)
        except BaseException:
            self._connection_slots.release()
            raise

    def process_request_thread(self, request: Any, client_address: Any) -> None:
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._connection_slots.release()

    def _refuse_busy(self, request: Any) -> None:
        """Answer 503 and close within a short bound; the request itself is never parsed.

        One bounded read swallows a request that is already in flight, so closing does
        not reset the connection and discard the reply on the client side.
        """
        try:
            request.settimeout(BUSY_REPLY_TIMEOUT_SECONDS)
            request.sendall(self._busy_reply)
            request.settimeout(BUSY_DRAIN_TIMEOUT_SECONDS)
            request.recv(BODY_DRAIN_CHUNK_BYTES)
        except OSError:
            pass  # the peer is gone or too slow: closing is all that is left to do
        finally:
            self.shutdown_request(request)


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
    host: str,
    port: int,
    data_dir: Path,
    token: str,
    *,
    access_log: bool = False,
    max_connections: int | None = None,
) -> ExchangeServer:
    """Validate the token, open the store and bind; serve with serve_forever()."""
    validate_token(token)
    return ExchangeServer(
        (host, port),
        ExchangeStore(Path(data_dir)),
        token,
        access_log=access_log,
        max_connections=max_connections,
    )


def _port(value: str) -> int:
    try:
        port = int(value)
    except ValueError:
        raise argparse.ArgumentTypeError(f"port must be an integer; got {value!r}") from None
    if not 0 <= port <= 65535:
        raise argparse.ArgumentTypeError(f"port must be 0..65535; got {port}")
    return port


def _max_connections(value: str) -> int:
    try:
        count = int(value)
    except ValueError:
        raise argparse.ArgumentTypeError(
            f"max connections must be an integer; got {value!r}"
        ) from None
    if not 1 <= count <= MAX_CONNECTIONS_LIMIT:
        raise argparse.ArgumentTypeError(
            f"max connections must be 1..{MAX_CONNECTIONS_LIMIT}; got {count}"
        )
    return count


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
    parser.add_argument(
        "--max-connections",
        type=_max_connections,
        default=None,
        help="most connections served at once; over the cap the server answers 503 "
        f"(default: {CONNECTIONS_PER_CPU} per CPU core, at least {MIN_MAX_CONNECTIONS}; "
        f"1..{MAX_CONNECTIONS_LIMIT})",
    )
    return parser.parse_args(argv)


def parse_set_password_args(argv: Sequence[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="aiworkhub_exchange set-password",
        description="Create or replace one login account in <data>/users.json.",
    )
    parser.add_argument("username", help=f"account name: {USERNAME_RULE}")
    parser.add_argument(
        "--data",
        type=Path,
        default=DEFAULT_DATA_DIR,
        help="data directory that holds users.json (default: exchange_server/data/)",
    )
    return parser.parse_args(argv)


def _read_new_password() -> str:
    """Ask twice with getpass on a TTY; otherwise read exactly one line of stdin."""
    stdin = sys.stdin
    if stdin is None:
        raise AccountError("there is no stdin to read the password from")
    if stdin.isatty():
        try:
            first = getpass.getpass("New password: ")
            second = getpass.getpass("Repeat the password: ")
        except EOFError:
            raise AccountError("stdin closed before the password was entered") from None
        if first != second:
            raise AccountError("the two passwords do not match")
        return first
    # One line only, bounded: a longer line fails the length rule instead of being cut.
    return stdin.readline(MAX_PASSWORD_CHARS + 2).rstrip("\r\n")


def set_password_main(argv: Sequence[str]) -> int:
    args = parse_set_password_args(argv)
    try:
        username = validate_username(args.username)
        password = validate_new_password(_read_new_password())
        path = set_password(args.data, username, password)
    except AccountError as exc:
        print(f"aiworkhub_exchange set-password: refused: {exc}", file=sys.stderr)
        return 2
    except UsersFileError as exc:
        print(f"aiworkhub_exchange set-password: failed: {exc}", file=sys.stderr)
        return 1
    print(f"aiworkhub_exchange set-password: saved account {username!r} in {path}", file=sys.stderr)
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    arguments = list(sys.argv[1:] if argv is None else argv)
    if arguments[:1] == ["set-password"]:
        return set_password_main(arguments[1:])
    args = parse_args(arguments)
    try:
        token = load_token(args.token_file)
    except TokenError as exc:
        print(f"aiworkhub_exchange: refusing to start: {exc}", file=sys.stderr)
        return 2
    try:
        server = build_server(
            args.host,
            args.port,
            args.data,
            token,
            access_log=not args.quiet,
            max_connections=args.max_connections,
        )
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
